"""임시 git 저장소에 하네스를 설치해 명령과 hook을 실제로 돌려 본다.

저장소 루트에서 python -X utf8 -m unittest discover tests
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "dynamic-stagegate-harness"
COMBOS = Path(__file__).resolve().parent / "combos"
sys.path.insert(0, str(PLUGIN))
from gatekit import parts as PT  # noqa: E402
PY = [sys.executable, "-X", "utf8"]
ENV = {k: v for k, v in os.environ.items() if k not in ("GATE_REVIEW", "CODEX_THREAD_ID")} | {"PYTHONDONTWRITEBYTECODE": "1"}
# 실제로 돌아 본 조합. 이 답이면 tests/combos/<이름>.toml 구조가 조립되어야 한다
ANSWERS = {
    "ml": {"work": "experiment", "run": "remote", "ships": "yes", "failure_cost": "time"},
    "service": {"work": "service", "tests": "yes"},
    "agent": {"work": "agent"},
    "solo": {"work": "service", "tests": "yes", "solo": "yes", "docs": "yes"},
}
# 검토자 대신 쓰는 claude. 받은 지시문과 옵션을 남기고 PASS를 돌려준다. 결과 파일이 있으면 그 내용을 돌려준다
FAKE_CLAUDE = '''import json, os, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
with open(os.environ["GATE_FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"prompt": prompt, "args": sys.argv[1:]}) + "\\n")
res = os.environ["GATE_FAKE_LOG"] + ".result"
out = json.load(open(res, encoding="utf-8")) if os.path.exists(res) else {"pass": True, "missing": []}
print(json.dumps({"structured_output": out, "session_id": "s", "total_cost_usd": 0.5}))
'''


def run(cmd, cwd, stdin=None, env=ENV):
    return subprocess.run(cmd, cwd=cwd, input=stdin, capture_output=True, text=True, encoding="utf-8", env=env)


class Repo(unittest.TestCase):
    """테스트마다 새 저장소. service 조합을 설치하고 chore에 quick 선택과 실행 상태를 더한다"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        (self.root / "src").mkdir()
        self.git("init", "-q", ".")
        for k, v in (("user.email", "t@t"), ("user.name", "t"), ("core.autocrlf", "false")):
            self.git("config", k, v)
        self.write("README.md", "x\n")
        self.git("add", ".")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return run(["git", *args], self.root)

    def gate(self, *args):
        return run([*PY, ".gate/gate.py", *args], self.root, env=getattr(self, "env", ENV))

    def fake_cli(self, name, code):
        """PATH 앞에 가짜 CLI를 둔다. 받은 지시문은 self.prompts(), 옵션은 self.calls()로 읽는다"""
        if not hasattr(self, "log"):
            d = Path(tempfile.mkdtemp())
            self.addCleanup(shutil.rmtree, d, True)
            self.log = d / "prompts.jsonl"
            self.env = ENV | {"PATH": str(d) + os.pathsep + ENV.get("PATH", ""), "GATE_FAKE_LOG": str(self.log)}
        d = self.log.parent
        (d / f"{name}.py").write_text(code, encoding="utf-8")
        if os.name == "nt":
            (d / f"{name}.bat").write_text(f'@"{sys.executable}" "{d / f"{name}.py"}" %*\n', encoding="utf-8")
        else:
            (d / name).write_text(f'#!/bin/sh\nexec "{sys.executable}" "{d / f"{name}.py"}" "$@"\n', encoding="utf-8")
            (d / name).chmod(0o755)

    def fake_reviewer(self):
        self.fake_cli("claude", FAKE_CLAUDE)

    def reviewer_says(self, ok, missing=()):
        """가짜 검토자가 다음 호출부터 돌려줄 결과"""
        Path(str(self.log) + ".result").write_text(json.dumps({"pass": ok, "missing": list(missing)}), encoding="utf-8")

    def calls(self):
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines()] if self.log.exists() else []

    def prompts(self):
        return [x["prompt"] for x in self.calls()]

    def install(self, *args, target=None):
        if args and args[0] in ANSWERS:
            args = [x for k, v in ANSWERS[args[0]].items() for x in ("--answer", f"{k}={v}")] + list(args[1:])
        return run([*PY, str(PLUGIN / "scripts" / "install.py"), *args, "--target", str(target or self.root)], self.root)

    def write(self, rel, text):
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text, encoding="utf-8", newline="\n")

    def edit(self, rel, *pairs):
        text = (self.root / rel).read_text(encoding="utf-8")
        for old, new in pairs:
            self.assertIn(old, text)
            text = text.replace(old, new)
        self.write(rel, text)

    def setup_harness(self):
        r = self.install("service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.edit(".gate/config.toml",
                  ('[kinds.chore]\nstates = ["IMPLEMENT", "RECORD"]',
                   '[kinds.chore]\nstates = ["IMPLEMENT", "RECORD"]\noptions = ["quick"]\n'
                   'when = {IMPLEMENT = {not = {option = "quick"}}}'),
                  ("[states.IMPLEMENT]\ncode = true", "[states.IMPLEMENT]\ncode = true\nrun = true"))
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        r = self.git("commit", "-qm", "harness: install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.git("add", ".gate/state.json")
        self.git("commit", "-qm", "chore: state")

    def guard(self, tool, **tool_input):
        """플러그인의 hook 진입점을 부른다. 막으면 이유, 통과하면 None"""
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                json.dumps({"tool_name": tool, "tool_input": tool_input}),
                ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)["hookSpecificOutput"]["permissionDecisionReason"] if r.stdout.strip() else None


class InstallTest(Repo):
    def test_하위_폴더에는_설치하지_않는다(self):
        (self.root / "sub").mkdir()
        r = self.install("service", target=self.root / "sub")
        self.assertIn("저장소의 루트가 아니다", r.stderr)
        self.assertEqual(list((self.root / "sub").iterdir()), [])

    def test_다른_git_hook이_있으면_복사하기_전에_멈춘다(self):
        self.write(".githooks/pre-commit", "#!/bin/sh\n")
        r = self.install("service")
        self.assertIn("stagegate 하네스 hook이 아니다", r.stderr)
        self.assertFalse((self.root / ".gate").exists())

    def test_설치하지_않은_프로젝트에서는_hook이_아무것도_하지_않는다(self):
        self.assertIsNone(self.guard("Write", file_path=str(self.root / "src" / "a.py")))

    def test_답으로_부품을_골라_조립하고_lock을_남긴다(self):
        r = self.install("service")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("  test-first: ", r.stdout.split("뺀 부품")[0])
        self.assertIn("  run-record: ", r.stdout.split("뺀 부품")[1])
        gate = self.root / ".gate"
        self.assertEqual(sorted(p.name for p in (gate / "parts").iterdir()),
                         ["bugfix", "chore", "diff-review", "feature", "test-first"])
        self.assertEqual((gate / "config.toml").read_text(encoding="utf-8"),
                         (COMBOS / "service.toml").read_text(encoding="utf-8"))
        self.assertIn('work = "service"', (gate / "local.toml").read_text(encoding="utf-8"))
        lock = json.loads((gate / "parts.lock").read_text(encoding="utf-8"))
        self.assertEqual(lock["feature"]["from"], lock["feature"]["hash"])
        self.assertEqual(self.gate("lint").returncode, 0, self.gate("lint").stdout)
        self.assertIn("- test-first v1 (library)", self.gate("parts").stdout)

    def test_dry_run은_쓰지_않고_함께_조립되지_않는_부품이면_멈춘다(self):
        r = self.install("--answer", "work=service", "--dry-run")
        self.assertIn("  feature: ", r.stdout)
        self.assertFalse((self.root / ".gate").exists())
        r = self.install("--answer", "work=experiment,service")
        self.assertIn("[states.PLAN]: experiment와 feature가 다르게 정의한다", r.stderr)
        self.assertFalse((self.root / ".gate").exists())

    def test_local_파일의_덮어쓰기가_조립_결과에_들어간다(self):
        self.write("in.toml", '[answers]\nwork = "agent"\n\n[project]\ncode = ["bot/*"]\n\n[states.RECORD]\ntodo = ["x"]\n')
        self.assertEqual(self.install("--local", "in.toml").returncode, 0)
        cfg = PT.tomllib.loads((self.root / ".gate" / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["project"]["code"], ["bot/*"])
        self.assertEqual(cfg["states"]["RECORD"]["todo"], ["x"])
        self.assertIn("checks", cfg["states"]["RECORD"])
        self.assertEqual(self.gate("lint").returncode, 0, self.gate("lint").stdout)

    def test_config를_직접_고치면_lint가_조립_결과와_다르다고_알린다(self):
        self.install("service")
        self.edit(".gate/config.toml", ("max_visits = 3", "max_visits = 9"))
        self.assertIn("config.toml이 부품과 local.toml을 조립한 결과와 다르다", self.gate("lint").stdout)

    def test_parts는_조건이_바뀐_부품을_알린다(self):
        self.install("--answer", "work=service")
        out = self.gate("parts").stdout
        self.assertIn("- test-first: ", out.split("쓰지 않는 라이브러리 부품")[1])
        self.assertNotIn("조건이 맞는다", out)
        self.edit(".gate/local.toml", ('work = "service"', 'work = "agent"\ntests = "yes"'))
        out = self.gate("parts").stdout
        self.assertIn("- feature v4 (library): 기능 경로(feature, refactor). 명세, 계획, 구현, 테스트, 기록으로 간다 "
                      "[조건이 거짓이 됐다(답 work = service, 아님(답 solo = yes)). 제거 제안서를 검토한다]", out)
        self.assertIn("(조건: 답 work = agent) [조건이 맞는다. 추가 제안서를 검토한다]", out)

    def test_update는_config를_그대로_둔다(self):
        self.setup_harness()
        before = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        r = self.install("--update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((self.root / ".gate" / "config.toml").read_text(encoding="utf-8"), before)


    def test_플러그인이_프로젝트의_엔진보다_새_버전이면_갱신을_권한다(self):
        def engine():
            return run([*PY, str(PLUGIN / "hooks" / "run.py"), "engine"], self.root, "{}",
                       ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout
        self.assertEqual(engine(), "")  # 설치하지 않은 프로젝트
        self.install("service")
        self.assertEqual(engine(), "")
        init = self.root / ".gate" / "gatekit" / "__init__.py"
        version = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertIn(f'"{version}"', init.read_text(encoding="utf-8"))
        init.write_text('__version__ = "0.3.0"\n', encoding="utf-8")
        self.assertIn(f"엔진은 0.3.0이고 설치된 플러그인은 {version}다", engine())
        init.write_text('__version__ = "99.0.0"\n', encoding="utf-8")
        self.assertEqual(engine(), "")

    def test_parts는_버전이_같아도_내용이_바뀐_라이브러리_부품을_알린다(self):
        self.install("service")
        self.assertNotIn("내용이 바뀌었다", self.gate("parts").stdout)
        self.edit(".gate/library/feature/part.toml", ("max_visits = 3", "max_visits = 4"))
        self.assertIn("라이브러리에서 내용이 바뀌었다(버전은 같다)", self.gate("parts").stdout)


class LintTest(Repo):
    def test_조합의_답으로_조립하면_기대_구조가_나오고_lint를_통과한다(self):
        self.setup_harness()
        for name, answers in ANSWERS.items():
            on, _ = PT.select(PT.load_parts(PLUGIN / "library"), self.root, answers)
            cfg, bad = PT.assemble(on)
            self.assertEqual(bad, [], name)
            text = PT.dumps(cfg, PT.HEAD)
            self.assertEqual(PT.tomllib.loads(text), cfg, name)
            self.assertEqual(text, (COMBOS / f"{name}.toml").read_text(encoding="utf-8"), name)
            r = self.gate("lint", "--file", str(COMBOS / f"{name}.toml"))
            self.assertEqual(r.returncode, 0, name + "\n" + r.stdout)

    def test_조립은_빠진_부품과_붙을_자리가_없는_부품을_문제로_낸다(self):
        lib = {p["name"]: p for p in PT.load_parts(PLUGIN / "library")}
        _, bad = PT.assemble([lib["test-first"], lib["bugfix"]])
        self.assertIn("test-first: 필요한 부품 feature이 없다", bad)
        self.assertIn("test-first: TESTFIRST를 넣을 자리(역할 implement)가 어느 종류에도 없다", bad)
        self.assertIn("test-first: attach 1번이 붙을 상태가 없다(역할 [], 상태 ['TEST'])", bad)
        cfg, bad = PT.assemble([lib["eval"], lib["bugfix"], lib["chore"], lib["diff-review"], lib["run-record"]])
        self.assertEqual(bad, [])
        self.assertEqual(cfg["kinds"]["behavior"]["states"][-4:], ["EVAL", "REVIEW", "RECORD", "REPLAN"])
        self.assertEqual(cfg["kinds"]["behavior"]["back"]["REVIEW"], ["IMPLEMENT", "EVALSET", "SPEC"])
        self.assertEqual(cfg["states"]["EVAL"]["checks"][0], {"check": "run_record", "part": "run-record"})

    def test_검토자_추론_단계는_claude가_받는_값만_쓴다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        self.write("bad.toml", text.replace('effort = "high"', 'effort = "highest"', 1))
        r = self.gate("lint", "--file", "bad.toml")
        self.assertEqual(r.returncode, 1)
        self.assertIn("[review] effort는 low, medium, high, xhigh, max 중 하나다(지금 highest)", r.stdout)

    def test_다른_종류에_오류가_있어도_검사의_빠진_키를_잡는다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        text = text.replace("[kinds.chore]", '[kinds.broken]\nstates = ["NOPE"]\n\n[kinds.chore]')
        text = text.replace('{check = "filled", section = "범위 밖", part = "feature"},',
                            '{check = "filled"},\n  {check = "commit_since"},')
        self.write("bad.toml", text)
        r = self.gate("lint", "--file", "bad.toml")
        self.assertEqual(r.returncode, 1)
        self.assertIn("broken: 상태 NOPE가 [states]에 없다", r.stdout)
        self.assertIn("feature/SPEC: filled에 필요한 키가 없다: section", r.stdout)
        self.assertIn("feature/SPEC: commit_since에 필요한 키가 없다: path", r.stdout)

    def test_보호_파일_목록은_줄일_수_없다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        self.write("bad.toml", text.replace("[project]", '[project]\nprotected = [".gate/config.toml"]', 1))
        r = self.gate("lint", "--file", "bad.toml")
        self.assertIn("protected에서 .gate/gatekit/를 뺄 수 없다", r.stdout)

    def test_back과_unchanged는_앞_상태만_가리킨다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        text = text.replace('back = {VERIFY = ["FIX", "REPRO"], REVIEW = ["FIX", "REPRO"]}', 'back = {FIX = ["VERIFY"]}')
        text = text.replace('{check = "unchanged", state = "REPRO",', '{check = "unchanged", state = "VERIFY",')
        self.write("bad.toml", text)
        r = self.gate("lint", "--file", "bad.toml")
        self.assertIn("bugfix.back.FIX: VERIFY가 FIX보다 앞 상태가 아니다", r.stdout)
        self.assertIn("bugfix/FIX: unchanged가 가리키는 VERIFY가 이 종류에서 FIX보다 앞 상태가 아니다", r.stdout)

    def test_review의_자리와_command의_use와_테스트_패턴을_본다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        text = text.replace("{plan}과 계획을", "{plan}과 {nope} {docs} 계획을").replace('use = "affected"', 'use = "bogus"')
        self.write("bad.toml", text.replace("\ntests = [", "\ntests_off = [", 1))
        r = self.gate("lint", "--file", "bad.toml")
        self.assertIn("REVIEW: review의 {nope}는 쓸 수 없는 자리다", r.stdout)
        self.assertIn("REVIEW: review에 {docs}를 쓰는데 [review] docs(검토자가 견줄 문서 목록)가 비었다", r.stdout)
        self.assertIn("chore/IMPLEMENT: command의 use는 test, affected 중 하나다(지금 bogus)", r.stdout)
        self.assertIn("feature/TEST: test_edits를 쓰는데 [project] tests가 비었다", r.stdout)

    def test_edit는_코드_상태에만_쓰고_covers는_절을_가리킨다(self):
        self.setup_harness()
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        text = text.replace('[states.TEST]\n', '[states.TEST]\nedit = "tests"\n').replace('from = "수용 기준"', 'from = "없는 절"')
        self.write("bad.toml", text)
        r = self.gate("lint", "--file", "bad.toml")
        self.assertIn('TEST: edit = "tests"는 code = true인 상태에 쓰고', r.stdout)
        self.assertIn("feature/TEST: covers이 가리키는 절 '없는 절'이 계획 틀에 없다", r.stdout)


class FlowTest(Repo):
    def setUp(self):
        super().setUp()
        self.setup_harness()

    def fill_chore(self, pid):
        self.edit(f"plans/{pid}.md",
                  ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 새 파일 |"),
                  ("- 바뀐 동작:", "- 바뀐 동작: a"), ("- 문서 영향:", "- 문서 영향: 없음"),
                  ("- 남은 일:", "- 남은 일: 없음"))

    def test_제목에_역슬래시가_있어도_시작한다(self):
        r = self.gate("start", "--kind", "chore", "--title", r"fix C:\path \1")
        self.assertEqual(r.returncode, 0, r.stderr)
        first = (self.root / "plans" / "P001.md").read_text(encoding="utf-8").splitlines()[0]
        self.assertEqual(first, r"# P001 fix C:\path \1")

    def test_run은_없는_시각을_받지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.assertNotEqual(self.gate("run", "P001", "--eta", "99:99", "--basis", "b").returncode, 0)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)

    def test_run은_실행_기록을_상태_파일만_바로_커밋한다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("docs/other.md", "x\n")
        r = self.gate("run", "P001", "--eta", "23:59", "--basis", "b")
        self.assertIn(".gate/state.json 커밋", r.stdout, r.stdout + r.stderr)
        self.assertEqual(self.git("status", "--porcelain", ".gate/state.json").stdout, "")
        self.assertIn("docs: P001 실행 기록", self.git("log", "-1", "--format=%s").stdout)
        self.assertEqual(self.git("show", "--name-only", "--format=", "HEAD").stdout.split(), [".gate/state.json"])

    def test_상태_파일을_추적하지_않으면_run과_stop이_상태_파일_커밋을_요구하지_않는다(self):
        self.write(".gitignore", "/.gate/state.json\n")
        self.git("rm", "-q", "--cached", ".gate/state.json")
        self.git("add", ".gitignore")
        self.assertEqual(self.git("commit", "-qm", "chore: 상태 파일 추적 끊기").returncode, 0)
        self.gate("start", "--kind", "chore", "--title", "t")
        cmd = "python -X utf8 .gate/gate.py run P001 --eta 23:59 --basis b"
        r = self.gate(*cmd.split()[4:])
        self.assertIn("git이 추적하지 않아 커밋하지 않았다", r.stdout, r.stdout + r.stderr)
        rows = [{"type": "user", "message": {"content": "실행 기록을 남겨"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                               "input": {"command": cmd}}]}}]
        log = self.root / "t.jsonl"
        log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "stop"], self.root,
                json.dumps({"transcript_path": str(log), "session_id": "s"}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertNotIn("block", r.stdout)
        # gate 명령과 hook은 엔진 폴더에 __pycache__를 남기지 않는다
        run([*PY, ".gate/gate.py", "status"], self.root, env={k: v for k, v in ENV.items() if k != "PYTHONDONTWRITEBYTECODE"})
        self.assertFalse((self.root / ".gate" / "gatekit" / "__pycache__").exists())

    def test_조건을_채우지_못하면_머문다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        r = self.gate("next", "P001")
        self.assertEqual(r.returncode, 1)
        self.assertIn("P001 IMPLEMENT에서 넘어가지 못했다", r.stdout)

    def test_chore는_코드를_커밋하고_기록을_채우면_끝난다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P001")
        self.git("add", "src/a.py", "plans")
        r = self.git("commit", "-qm", "feat: a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)
        self.assertIn("모든 상태를 지났다", self.gate("next", "P001").stdout)

    def test_pre_commit은_계획에_없는_코드_파일을_막는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.fill_chore("P001")
        self.write("src/other.py", "b = 2\n")
        self.git("add", "src/other.py")
        r = self.git("commit", "-qm", "feat: other")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("src/other.py", r.stdout + r.stderr)

    def test_변경_파일_표의_설명_칸에_적은_경로는_고칠_파일로_치지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.fill_chore("P001")
        self.edit("plans/P001.md", ("| src/a.py | 새 파일 |", "| src/a.py | src/other.py와 같은 형식 |"))
        self.write("src/other.py", "b = 2\n")
        self.git("add", "src/other.py")
        r = self.git("commit", "-qm", "feat: other")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("src/other.py", r.stdout + r.stderr)

    def test_괄호와_대괄호가_든_파일_이름을_변경_파일_표에서_읽는다(self):
        names = ["src/[id].tsx", "src/(tabs)/index.tsx", "src/[[...slug]]/page.tsx", "src/@modal/(.)photo/[id]/page.tsx",
                 "src/patches/@azzapp+react-native-skia-video+1.0.patch", "src/blog.$slug.tsx"]
        self.gate("start", "--kind", "chore", "--title", "t")
        cells = [*names, "src/a.py(새 파일)", "src/b.py(new)", "`src/c.py`", "[d](src/d.py)", "(src/e.py)"]
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n"
                                    + "\n".join(f"| {c} | x |" for c in cells)))
        for f in [*names, "src/a.py", "src/b.py", "src/c.py", "src/d.py", "src/e.py"]:
            self.assertIsNone(self.guard("Write", file_path=str(self.root / f)), f)
        self.assertIsNotNone(self.guard("Write", file_path=str(self.root / "src/index.tsx")))
        self.edit("plans/P001.md", *((f"| {c} | x |\n", "") for c in cells[5:-1]), (f"| {cells[-1]} | x |", ""))  # chore 상한은 5개다
        for f in names[:5]:
            self.write(f, "x\n")
        self.git("add", "src", "plans")
        r = self.git("commit", "-qm", "feat: x")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.edit("plans/P001.md", ("| src/[id].tsx |", "| src/(tabs)/* |"))
        self.assertIn("묶어 적은 경로가 있다: src/(tabs)/*", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("| src/(tabs)/* |", "| src/[id].tsx |"))
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)

    def test_변경_파일_표에_별표로_묶은_경로가_있으면_넘기지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.fill_chore("P001")
        self.edit("plans/P001.md", ("| src/a.py | 새 파일 |", "| src/a.py | 새 파일 |\n| `src/img/*` | 지움 |\n| docs/* | 문서 |"))
        self.assertIn("묶어 적은 경로가 있다: src/img/*. ", self.gate("next", "P001").stdout)

    def test_commit_msg는_하네스_커밋을_따로_두게_한다(self):
        self.write(".gate/GATE.md", "x\n")
        self.git("add", ".gate/GATE.md")
        self.assertNotEqual(self.git("commit", "-qm", "docs: gate").returncode, 0)
        self.assertEqual(self.git("commit", "-qm", "harness: gate 문서").returncode, 0)

    def test_건너뛴_상태는_들어온_횟수에_넣지_않는다(self):
        r = self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
        self.assertIn("P001 t: RECORD", r.stdout)
        rows = [line for line in self.gate("diagnose").stdout.splitlines() if line.startswith("| chore | IMPLEMENT")]
        self.assertEqual(rows, ["| chore | IMPLEMENT | 0 | 0 | 1 | 0 |  |  |  |"])

    def test_status는_경로에_지금_위치와_회차를_표시한다(self):
        self.gate("start", "--kind", "chore", "--title", "q", "--with", "quick")
        self.assertIn("  IMPLEMENT 건너뜀 → [RECORD] → DONE", self.gate("status").stdout)
        self.gate("start", "--kind", "chore", "--title", "t")
        self.assertIn("  [IMPLEMENT] → RECORD → DONE", self.gate("status").stdout)
        self.assertEqual(self.gate("status", "--line").stdout.splitlines(),
                         ["q  IMPLEMENT 건너뜀 → [RECORD] → DONE", "t  [IMPLEMENT] → RECORD → DONE"])
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P002")
        self.git("add", "src/a.py", "plans")
        self.git("commit", "-qm", "feat: a")
        self.gate("next", "P002")
        self.assertIn("  IMPLEMENT ✓ → [RECORD] → DONE", self.gate("status").stdout)
        self.gate("back", "P002", "IMPLEMENT", "--why", "w", "--defect", "plan")
        self.assertIn("  [IMPLEMENT 2회차] → RECORD → DONE", self.gate("status").stdout)

    def test_다시_들어온_상태는_할_일을_한_줄로_줄이고_진단에_고정_비용을_낸다(self):
        self.gate("start", "--kind", "chore", "--title", "q", "--with", "quick")
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P002")
        self.git("add", "src/a.py", "plans")
        self.git("commit", "-qm", "feat: a")
        self.gate("next", "P002")
        out = self.gate("back", "P002", "IMPLEMENT", "--why", "w", "--defect", "plan").stdout
        self.assertIn("2회차라 할 일은 앞 방문과 같다. 전문은 python -X utf8 .gate/gate.py status P002", out)
        out = self.gate("status", "P002").stdout
        self.assertIn("P002 t: IMPLEMENT", out)
        self.assertNotIn("P001", out)
        self.assertIn("코드를 커밋한다", out)
        diag = self.gate("diagnose").stdout
        self.assertIn("## 하네스 고정 비용", diag)
        self.assertRegex(diag, r"- SessionStart 주입: [\d,]+자\(상한 6,000자\)")

    def test_back은_max_visits에서_멈춘다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P001")
        self.git("add", "src/a.py", "plans")
        self.git("commit", "-qm", "feat: a")
        for _ in range(2):
            self.assertEqual(self.gate("next", "P001").returncode, 0)
            self.assertEqual(self.gate("back", "P001", "IMPLEMENT", "--why", "w", "--defect", "plan").returncode, 0)
        self.assertEqual(self.gate("next", "P001").returncode, 0)
        r = self.gate("back", "P001", "IMPLEMENT", "--why", "w", "--defect", "plan")
        self.assertIn("3번 들어왔다", r.stderr)

    def test_changed_조건은_계획_파일이_이름을_든_파일만_센다(self):
        self.edit(".gate/config.toml", ('when = {IMPLEMENT = {not = {option = "quick"}}}',
                                        'when = {IMPLEMENT = {not = {option = "quick"}}, RECORD = {changed = ["docs/*"]}}'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: 문서가 바뀐 계획만 RECORD").returncode, 0)
        for pid, doc, named in (("P001", "docs/x.md", False), ("P002", "docs/y.md", True)):
            self.gate("start", "--kind", "chore", "--title", "t")
            self.write("src/a.py", f"a = '{pid}'\n")
            self.write(doc, "x\n")
            self.fill_chore(pid)
            if named:
                self.edit(f"plans/{pid}.md", ("| src/a.py | 새 파일 |", f"| src/a.py | 새 파일 |\n| {doc} | 설명 |"))
            self.git("add", "src/a.py", doc, "plans")
            self.git("commit", "-qm", f"feat: {pid}")
            out = self.gate("next", pid).stdout
            self.assertIn(f"{pid} t: RECORD" if named else "건너뜀: RECORD", out)

    def test_진입_상한은_승인으로_그_상태만_한_번_더_열고_답을_기다리는_동안_stop이_막지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P001")
        self.git("add", "src/a.py", "plans")
        self.git("commit", "-qm", "feat: a")
        back = ["back", "P001", "IMPLEMENT", "--why", "w", "--defect", "plan"]
        for _ in range(2):
            self.gate("next", "P001")
            self.gate(*back, "--approved", "상한 전이라 쓰이지 않는다")
        self.gate("next", "P001")
        r = self.gate(*back)
        self.assertIn("--approved", r.stderr)

        def plan():
            return json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]
        self.assertEqual((plan().get("cap_wait", {}).get("state"), plan().get("extra_visits")), ("IMPLEMENT", None))
        cmd = "python -X utf8 .gate/gate.py " + " ".join(back)
        rows = [{"type": "user", "message": {"content": "다시 해 볼까"}},
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t1", "name": "Bash",
                                                               "input": {"command": cmd}}]}}]
        log = self.root / "t.jsonl"
        log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "stop"], self.root,
                json.dumps({"transcript_path": str(log), "session_id": "s"}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertNotIn("RECORD에 머물러", r.stdout)
        self.assertEqual(self.gate(*back, "--approved", "한 번 더 해").returncode, 0)
        self.assertEqual((plan().get("cap_wait"), plan()["extra_visits"]), (None, {"IMPLEMENT": 1}))

    def test_종류의_상한을_벗어나면_커밋과_next를_막는다(self):
        self.edit(".gate/config.toml", ("limit = {max_files = 5}", "limit = {max_files = 1}"))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: 상한").returncode, 0)
        self.assertIn("상한: max_files=1", self.gate("describe").stdout)
        self.gate("start", "--kind", "chore", "--title", "t")
        self.fill_chore("P001")
        self.edit("plans/P001.md", ("| src/a.py | 새 파일 |", "| src/a.py | 새 파일 |\n| src/b.py | 새 파일 |"))
        self.write("src/a.py", "a = 2\n")
        self.git("add", "src/a.py")
        r = self.git("commit", "-qm", "feat: a")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("chore 종류의 상한(max_files=1)을 벗어났다", r.stdout + r.stderr)
        r = self.gate("next", "P001")
        self.assertEqual(r.returncode, 1)
        self.assertIn("chore 종류의 상한(max_files=1)을 벗어났다", r.stdout)

    def bugfix_to_fix(self):
        """bugfix 계획을 REPRO에서 넘겨 FIX에 두고, 고친 코드까지 커밋한다"""
        self.gate("start", "--kind", "bugfix", "--title", "b")
        self.edit("plans/P001.md", ("- 증상:", "- 증상: 표시가 없다"),
                  ("- 재현 명령:", "- 재현 명령: git grep -q FIXED -- src/a.py"),
                  ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 표시를 더함 |"))
        self.git("add", "plans")
        self.assertEqual(self.git("commit", "-qm", "test: 재현").returncode, 0)
        self.assertIn("P001 b: FIX", self.gate("next", "P001").stdout)
        self.write("src/a.py", "a = 2  # FIXED\n")
        self.edit("plans/P001.md", ("## 원인\n", "## 원인\n\n표시가 빠져 있었다.\n"))
        self.git("add", "src/a.py", "plans")
        self.assertEqual(self.git("commit", "-qm", "fix: 표시").returncode, 0)

    def test_넘긴_뒤_재현_명령을_바꾸면_막는다(self):
        self.bugfix_to_fix()
        self.edit("plans/P001.md", ("git grep -q FIXED -- src/a.py", "git status"))
        r = self.gate("next", "P001")
        self.assertEqual(r.returncode, 1)
        self.assertIn("REPRO를 넘긴 뒤 '재현: 재현 명령'이 바뀌었다", r.stdout)
        self.edit("plans/P001.md", ("- 재현 명령: git status", "- 재현 명령: git grep -q FIXED -- src/a.py"))
        self.assertIn("P001 b: VERIFY", self.gate("next", "P001").stdout)

    def test_back은_적어_둔_경로로만_가고_진단에_경로별로_남는다(self):
        self.edit(".gate/config.toml", ('back = {VERIFY = ["FIX", "REPRO"], REVIEW', 'back = {VERIFY = ["FIX"], REVIEW'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: back 경로").returncode, 0)
        self.assertIn("VERIFY -.-> FIX", self.gate("describe", "--mermaid").stdout)
        self.bugfix_to_fix()
        self.assertEqual(self.gate("next", "P001").returncode, 0)
        r = self.gate("back", "P001", "REPRO", "--why", "w", "--defect", "plan")
        self.assertIn("VERIFY에서는 FIX로만 돌아갈 수 있다", r.stderr)
        self.assertEqual(self.gate("back", "P001", "FIX", "--why", "덜 고침", "--defect", "plan").returncode, 0)
        self.assertIn("| bugfix | VERIFY | FIX | 1 | 덜 고침 |", self.gate("diagnose").stdout)

    def test_실패해야_하는_명령이_테스트를_돌리지_못하면_막는다(self):
        self.gate("start", "--kind", "bugfix", "--title", "b")
        self.edit("plans/P001.md", ("- 증상:", "- 증상: x"), ("- 재현 명령:", "- 재현 명령: gate_no_such_cmd_xyz --run"))
        self.assertIn("gate_no_such_cmd_xyz를 찾지 못했다", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("gate_no_such_cmd_xyz --run", f'"{sys.executable}" -c "raise SystemExit(5)"'))
        self.assertIn("테스트를 돌리지 못한 것으로 보인다(종료 코드 5)", self.gate("next", "P001").stdout)

    def runx(self):
        """chore를 IMPLEMENT, RUNX(실행 상태), RECORD로 바꾸고 RUNX에서 코드와 IMPLEMENT의 변경 파일 절이 그대로인지 본다"""
        self.edit(".gate/config.toml",
                  ('[kinds.chore]\nstates = ["IMPLEMENT", "RECORD"]',
                   '[kinds.chore]\nstates = ["IMPLEMENT", "RUNX", "RECORD"]\nback = {RUNX = ["IMPLEMENT"]}'),
                  ("[states.RECORD]", '[states.RUNX]\nrun = true\nchecks = [\n  {check = "code_unchanged"},\n'
                   '  {check = "unchanged", state = "IMPLEMENT", sections = ["변경 파일"]},\n]\n\n[states.RECORD]'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: runx").returncode, 0)
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P001")
        self.git("add", "src/a.py", "plans")
        self.assertEqual(self.git("commit", "-qm", "feat: a").returncode, 0)
        self.assertIn("P001 t: RUNX", self.gate("next", "P001").stdout)

    def test_실행_상태에_들어온_뒤_계획의_코드가_바뀌면_막는다(self):
        self.runx()
        self.write("src/a.py", "a = 3\n")
        r = self.gate("next", "P001")
        self.assertIn("RUNX에 들어온 뒤 계획의 코드 파일 src/a.py가 바뀌었다", r.stdout)
        self.write("src/a.py", "a = 2\n")
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)

    def test_실행_기록은_다시_적으면_바뀌고_상태를_옮기면_빠진다(self):
        self.runx()
        self.gate("run", "P001", "--eta", "23:58", "--basis", "b")
        self.gate("run", "P001", "--eta", "23:59", "--basis", "표본 실행 뒤 다시 잼")
        self.assertIn("23:59쯤 끝남", self.gate("status", "--line").stdout)
        self.gate("back", "P001", "IMPLEMENT", "--why", "결과를 봄", "--defect", "plan")
        self.assertNotIn("끝남", self.gate("status", "--line").stdout)
        self.assertIn("P001 t: RUNX", self.gate("next", "P001").stdout)
        self.assertNotIn("끝남", self.gate("status").stdout)
        state = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual([r["eta"] for r in state["plans"]["P001"]["runs"]], ["23:59"])

    def test_gate_run_뒤에는_back으로_다시_넘겨도_unchanged_기준이_그대로다(self):
        self.runx()
        self.assertEqual(self.gate("back", "P001", "IMPLEMENT", "--why", "실행 전", "--defect", "plan").returncode, 0)
        self.edit("plans/P001.md", ("| src/a.py | 새 파일 |", "| src/a.py | 새 파일, 설명 고침 |"))
        self.assertIn("P001 t: RUNX", self.gate("next", "P001").stdout)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)
        self.assertEqual(self.gate("back", "P001", "IMPLEMENT", "--why", "결과를 봄", "--defect", "plan").returncode, 0)
        self.edit("plans/P001.md", ("| src/a.py | 새 파일, 설명 고침 |", "| src/a.py | 결과 뒤 고침 |"))
        self.assertIn("P001 t: RUNX", self.gate("next", "P001").stdout)
        r = self.gate("next", "P001")
        self.assertIn("gate run 뒤라 IMPLEMENT를 다시 넘겨도 기준이 그대로다", r.stdout)

    def test_SessionStart는_status_절의_항목_머리만_상한_안으로_넣는다(self):
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        text = text.replace("[project]\n", '[project]\nstatus_file = "docs/status.md"\nstatus_sections = ["다음에 볼 것"]\n', 1)
        self.write(".gate/config.toml", text)
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: status").returncode, 0)
        items = "\n".join(f"{i}. 항목 {i} " + "긴 설명 " * 200 for i in range(1, 60))
        self.write("docs/status.md", "# 상태\n\n## 다음에 볼 것\n\n" + items + "\n")
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}",
                ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(ctx), 6200)
        self.assertIn("## 다음에 볼 것(머리)\n1. 항목 1 긴 설명", ctx)
        self.assertIn("…", ctx)

    def bump_structure(self, *pairs):
        """adopt를 거치지 않고 구조를 다음 버전으로 바꾼다(앞 버전은 history에 남긴다)"""
        cfg = self.root / ".gate" / "config.toml"
        (self.root / ".gate" / "history").mkdir(exist_ok=True)
        shutil.copy(cfg, self.root / ".gate" / "history" / "v1.toml")
        self.edit(".gate/config.toml", ("version = 1", "version = 2"), *pairs)

    def test_구조가_바뀌어도_진행_중인_계획은_시작할_때의_project_값을_쓴다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.fill_chore("P001")
        self.bump_structure(('code = ["src/*", "app/*",', 'code = ["app/*",'), ("max_visits = 3", "max_visits = 1"))
        # 새 구조에서는 src/가 코드가 아니지만, v1로 시작한 P001에서는 코드라 표에 없는 파일은 막는다
        self.assertIn("'변경 파일' 절에 없어", self.guard("Write", file_path=str(self.root / "src" / "other.py")))
        self.assertIsNone(self.guard("Write", file_path=str(self.root / "src" / "a.py")))
        self.write("src/other.py", "b = 2\n")
        self.git("add", "src/other.py")
        self.assertIn("src/other.py: 코드를 고치는 상태인 계획", self.gate("git-pre-commit").stdout)
        self.git("reset", "-q", "src/other.py")
        (self.root / "src" / "other.py").unlink()
        self.write("src/a.py", "a = 2\n")
        self.git("add", "src/a.py", "plans")
        r = self.git("commit", "-qm", "feat: a")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)  # v1의 files_section과 code로 파일을 찾는다
        self.gate("back", "P001", "IMPLEMENT", "--why", "w", "--defect", "plan")  # v1의 max_visits 3이라 한 번 더 들어올 수 있다
        self.assertIn("P001 t: IMPLEMENT", self.gate("status").stdout)

    def test_엔진이_바뀐_진행_중_계획을_알리고_update가_경고한다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.assertNotIn("엔진 바뀜", self.gate("status").stdout)
        with open(self.root / ".gate" / "gatekit" / "checks.py", "a", encoding="utf-8") as f:
            f.write("\n# 엔진 수정\n")
        self.assertIn("엔진 바뀜", self.gate("status").stdout)
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}",
                ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertIn("[엔진 변경] P001", r.stdout)
        r = self.install("--update")
        self.assertIn("경고: 진행 중인 계획 P001", r.stdout)
        self.assertNotIn("엔진 바뀜", self.gate("status").stdout)  # 시작할 때와 같은 엔진으로 돌아왔다

    def test_chore는_affected_명령에_계획의_파일을_넣어_돌린다(self):
        self.edit(".gate/config.toml", ('affected = ""', 'affected = "git grep -q zzz -- {files}"'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: affected").returncode, 0)
        self.gate("start", "--kind", "chore", "--title", "t")
        self.write("src/a.py", "a = 2\n")
        self.fill_chore("P001")
        self.git("add", "src/a.py", "plans")
        self.git("commit", "-qm", "feat: a")
        r = self.gate("next", "P001")
        self.assertEqual(r.returncode, 1)
        self.assertIn("`git grep -q zzz -- src/a.py`가 통과해야 하는데", r.stdout)

    def test_바이너리_파일은_폴더와_확장자로_묶어_적을_수_있다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        rows = lambda *cells: "| 파일 | 바꿀 내용 |\n|---|---|" + "".join(f"\n| {c} | x |" for c in cells)
        self.edit("plans/P001.md", (rows(), rows("src/snd/*.mp3")))
        for path, ok in (("src/snd/a.mp3", True), ("src/snd/B.MP3", True), ("src/snd/a.py", False),
                         ("src/snd/sub/a.mp3", False), ("src/a.mp3", False)):
            self.assertEqual(self.guard("Write", file_path=str(self.root / path)) is None, ok, path)
        for i in range(7):  # chore 상한 5개는 묶음을 하나로 센다
            self.write(f"src/snd/{i}.mp3", "x\n")
        self.git("add", "src")
        r = self.git("commit", "-qm", "feat: 소리")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.write("src/snd/x.py", "x = 1\n")
        self.git("add", "src")
        self.assertIn("src/snd/x.py: 코드를 고치는 상태인 계획의", self.git("commit", "-qm", "feat: x").stderr)
        self.git("rm", "-qf", "src/snd/x.py")
        for bad in ("src/snd/", "src/snd/*.py", "src/*/a.mp3", "src/snd/*"):
            self.edit("plans/P001.md", ("| src/snd/*.mp3 |", f"| {bad} |"))
            self.assertIn(f"묶어 적은 경로가 있다: {bad}. ", self.gate("next", "P001").stdout)
            self.edit("plans/P001.md", (f"| {bad} |", "| src/snd/*.mp3 |"))
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)


class RecordTest(Repo):
    """닫힌 계획 보관과 색인, 사고 기록과 성적, 부품이 더하는 검사와 막을 명령"""

    def setUp(self):
        super().setUp()
        self.setup_harness()

    def commit(self, msg, *paths):
        self.git("add", *paths)
        r = self.git("commit", "-qm", msg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def chore(self, n, note="x"):
        """chore 계획 하나를 quick으로 시작해 끝낸다"""
        pid = f"P{n:03d}"
        self.assertIn(f"{pid} c{n}: RECORD", self.gate("start", "--kind", "chore", "--title", f"c{n}", "--with", "quick").stdout)
        self.edit(f"plans/{pid}.md", ("- 바뀐 동작:", f"- 바뀐 동작: {note}"), ("- 문서 영향:", "- 문서 영향: 없음"),
                  ("- 남은 일:", "- 남은 일: 없음"))
        r = self.gate("next", pid)
        self.assertIn("모든 상태를 지났다", r.stdout, r.stdout + r.stderr)
        return r

    def events(self):
        f = self.root / ".git" / "gate-events.jsonl"
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []

    def test_닫힌_계획은_색인에_남고_오래된_것은_보관_파일로_옮긴다(self):
        self.edit(".gate/config.toml", ('index = "plans/INDEX.md"', 'index = "plans/INDEX.md"\nkeep_closed = 2'))
        self.commit("harness: keep", ".gate/config.toml")
        self.chore(1, "첫째")
        self.chore(2)
        self.assertIn("닫힌 계획 P001를 .gate/state-archive.jsonl로 옮겼다", self.chore(3).stdout)
        state = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(sorted(state["plans"]), ["P002", "P003"])
        index = (self.root / "plans" / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("| P001 | c1 | chore | 끝남 |", index)
        self.assertIn("| 첫째 |", index)
        self.assertIn("P004 n: RECORD", self.gate("start", "--kind", "chore", "--title", "n", "--with", "quick",
                                                  "--from", "P001").stdout)
        diag = self.gate("diagnose").stdout
        self.assertIn("보관한 계획 1개", diag)
        self.assertIn("| chore | RECORD | 4 |", diag)

    def test_계획이_속한_기능을_색인에_적고_닫힌_계획도_파일에서_읽는다(self):
        self.chore(1)
        self.edit("plans/P001.md", ("- 기능:", "- 기능: 편집기"))
        self.gate("start", "--kind", "chore", "--title", "n", "--with", "quick", "--feature", "홈")
        self.assertIn("- 기능: 홈\n", (self.root / "plans" / "P002.md").read_text(encoding="utf-8"))
        self.gate("abandon", "P002", "--why", "w")
        index = (self.root / "plans" / "INDEX.md").read_text(encoding="utf-8").splitlines()
        self.assertIn("| 편집기 | 없음 | P001 |", index)
        self.assertFalse([x for x in index if x.startswith("| 홈 |")])  # 그만둔 계획뿐인 기능은 표에 없다
        rows = [x for x in index if x.startswith("| P00")]
        self.assertTrue(rows[0].endswith("| 편집기 |") and rows[1].endswith("| 홈 |"), index)

    def test_상태_기록이_없는_저장소에서도_계획_파일을_덮어쓰지_않고_색인의_행을_지우지_않는다(self):
        self.chore(1, "첫째")
        self.chore(2)
        plan = (self.root / "plans" / "P002.md").read_text(encoding="utf-8")
        (self.root / ".gate" / "state.json").unlink()  # 상태 파일을 추적하지 않는 저장소를 새로 받은 상황
        self.chore(3)
        self.assertEqual((self.root / "plans" / "P002.md").read_text(encoding="utf-8"), plan)
        index = (self.root / "plans" / "INDEX.md").read_text(encoding="utf-8")
        self.assertEqual([x[2:6] for x in index.splitlines() if x.startswith("| P")], ["P001", "P002", "P003"])
        self.assertIn("| 첫째 |", index)

    def test_back은_결함_분류를_받아_사고로_남기고_잡는_부품이_없으면_생성을_제안한다(self):
        for n in (1, 2):
            self.gate("start", "--kind", "bugfix", "--title", f"b{n}")
            self.assertIn("--defect", self.gate("back", f"P00{n}", "REPRO", "--why", "w").stderr)
        state = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("incidents", state)
        r = self.gate("incident", "--defect", "env", "--plan", "P001", "--state", "VERIFY", "--note", "서버 파이썬 버전이 달랐다")
        self.assertIn("사고 I001(env)", r.stdout)
        self.gate("incident", "--defect", "env", "--plan", "P002", "--note", "CI 환경 변수가 빠졌다")
        self.gate("incident", "--defect", "logic", "--plan", "P002", "--note", "경계값을 놓쳤다")
        diag = self.gate("diagnose").stdout
        self.assertIn("| I001 | env | P001 | VERIFY | result | 서버 파이썬 버전이 달랐다 |", diag)
        self.assertIn("- 생성: 결함 분류 env(실행 환경)가 계획 P001, P002에서 나왔는데 이 분류를 잡는 부품이 없다(사고 I001, I002)", diag)
        self.assertIn("- 강화: diff-review(잡으려는 분류 logic)를 쓰는데 그 분류의 결함이 1번 나왔다(사고 I003)", diag)
        self.assertIn("| diff-review | 0 | 0 | 0 | 0 | 0 | I003 |", diag)

    def test_incident의_quote는_이번_턴_사용자_입력에_있어야_한다(self):
        log = self.root / "t.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"content": "그 실험은 누수가 있었어"}}) + "\n", encoding="utf-8")
        cmd = 'python -X utf8 .gate/gate.py incident --defect data --note "누수가 있었다" --quote "{}"'
        ask = lambda q: run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                            json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd.format(q)},
                                        "transcript_path": str(log)}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout
        self.assertEqual(ask("누수가 있었어").strip(), "")
        self.assertIn("이번 턴 사용자 입력에 없다", ask("전부 틀렸어"))

    def test_사용자_피드백은_이번_턴_문장만_남고_같은_대상에_쌓이면_초안을_낸다(self):
        log = self.root / "t.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"content": "IDEATE 축 일곱 개는 너무 많아"}}) + "\n",
                       encoding="utf-8")
        cmd = 'python -X utf8 .gate/gate.py feedback --kind correction --target feature --quote "{}"'
        ask = lambda q: run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                            json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd.format(q)},
                                        "transcript_path": str(log)}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout
        self.assertEqual(ask("축 일곱 개는 너무 많아").strip(), "")
        self.assertIn("feedback --quote의 문장이 이번 턴 사용자 입력에 없다", ask("축을 줄여"))
        self.gate("start", "--kind", "chore", "--title", "c")
        self.assertIn("피드백 F001(correction, feature)", self.gate("feedback", "--kind", "correction", "--target", "feature",
                                                                   "--quote", "축이 너무 많아", "--plan", "P001").stdout)
        self.assertNotIn("- 사용자 피드백:", self.gate("diagnose").stdout)
        self.gate("feedback", "--kind", "reject", "--target", "feature", "--quote", "그 제안은 안 받아")
        diag = self.gate("diagnose").stdout
        self.assertIn("| F002 | reject | feature |  |", diag)
        self.assertIn("- 사용자 피드백: feature에 사용자의 정정이나 거절이 2번 쌓였다(correction, reject, F001, F002)", diag)

    def test_막힌_뒤_구조가_그대로인_채_통과하면_고쳐서_통과고_부품별로_모인다(self):
        self.gate("start", "--kind", "chore", "--title", "c", "--with", "quick")
        self.assertEqual(self.gate("next", "P001").returncode, 1)
        ev = self.events()
        self.assertEqual([(e["kind"], e["part"], e["v"]) for e in ev], [("next", "feature", 1)] * 3)
        self.edit("plans/P001.md", ("- 바뀐 동작:", "- 바뀐 동작: x"), ("- 문서 영향:", "- 문서 영향: 없음"),
                  ("- 남은 일:", "- 남은 일: 없음"))
        self.gate("next", "P001")
        self.assertIsNotNone(self.guard("Write", file_path=str(self.root / "src" / "a.py")))
        self.assertIsNone(self.guard("Write", file_path=str(self.root / "docs" / "a.md")))
        diag = self.gate("diagnose").stdout
        self.assertIn("| feature | 3 | 3 | 0 | 0 | 0 | 0 |", diag)
        self.assertIn("| 엔진 | 1 | 0 | 0 | 1 | 0 | 0 |", diag)
        # 막혔던 편집이 구조가 바뀐 뒤에 통과하면 오탐이다
        self.gate("start", "--kind", "chore", "--title", "d")
        self.edit("plans/P002.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | x |"))
        self.edit(".gate/config.toml", ("version = 1", "version = 2"))
        shutil.copy2(self.root / ".gate" / "config.toml", self.root / "v1.toml")
        (self.root / ".gate" / "history").mkdir()
        self.edit("v1.toml", ("version = 2", "version = 1"))
        shutil.move(self.root / "v1.toml", self.root / ".gate" / "history" / "v1.toml")
        self.assertIsNone(self.guard("Write", file_path=str(self.root / "src" / "a.py")))
        self.assertIn("| 엔진 | 1 | 0 | 1 | 0 | 0 | 0 |", self.gate("diagnose").stdout)

    def test_관찰_검사는_막지_않고_기록하며_여러_계획에서_걸리면_올리기_초안을_낸다(self):
        self.edit(".gate/config.toml", ('{check = "filled", section = "기록", items = ["바뀐 동작", "문서 영향", "남은 일"], part = "feature"}',
                                        '{check = "filled", section = "기록", items = ["바뀐 동작", "문서 영향", "남은 일"], part = "feature", '
                                        'observe = true}'))
        for pid in ("P001", "P002"):
            self.gate("start", "--kind", "chore", "--title", "c", "--with", "quick")
            out = self.gate("next", pid).stdout
            self.assertIn("관찰(filled, 막지 않음): '기록' 절의 '바뀐 동작'", out)
            self.assertIn(f"{pid} c: 모든 상태를 지났다", out)
        self.assertEqual({e["kind"] for e in self.events()} - {"pass"}, {"observe"})
        diag = self.gate("diagnose").stdout
        self.assertIn("| feature | 0 | 0 | 0 | 0 | 6 | 0 |", diag)
        self.assertIn("- 관찰 올리기: feature의 관찰 검사 filled가 계획 P001, P002에서 막았을 것이다", diag)
        self.assertNotIn("## 막힌 기록(마지막 adopt 뒤)\n\n- observe", diag)
        self.write("probe.py", "import json, sys\nsys.path.insert(0, '.gate')\nfrom gatekit import evolve, parts\n"
                   "old = parts.tomllib.loads(open('.gate/config.toml', encoding='utf-8').read())\n"
                   "new = json.loads(json.dumps(old))\nc = new['states']['RECORD']['checks'][0]\nc.pop('observe')\n"
                   "up = evolve.weakened(old, new)\nnew['states']['IMPLEMENT']['checks'][0]['observe'] = True\n"
                   "print(json.dumps({'up': up, 'down': evolve.weakened(old, new)}, ensure_ascii=False))\n")
        got = json.loads(run([*PY, "probe.py"], self.root).stdout)
        self.assertEqual(got["up"], [])
        self.assertTrue(got["down"])
        for x in got["down"]:
            self.assertIn("files_listed()가 관찰로 내려간다(막지 않는다)", x)

    def test_막힌_기록이_상한을_넘으면_성적으로_접는다(self):
        self.edit(".gate/config.toml", ('index = "plans/INDEX.md"', 'index = "plans/INDEX.md"\nevents_keep = 2'))
        self.gate("start", "--kind", "chore", "--title", "c", "--with", "quick")
        self.gate("next", "P001")
        self.gate("next", "P001")
        self.assertEqual(len(self.events()), 6)
        out = self.gate("diagnose").stdout
        self.assertIn("막힌 기록 4줄을 .gate/scorecard.json으로 접었다", out)
        self.assertEqual(len(self.events()), 2)
        self.assertIn("| feature | 6 | 0 | 0 | 6 | 0 | 0 |", out)

    def test_부품의_checks_모듈과_막을_명령이_제안서로_들어간다(self):
        self.fake_reviewer()
        self.git("checkout", "-q", ".gate/config.toml")
        self.gate("propose", "H001")
        d = ".gate/proposals/H001/parts/no-todo/"
        self.write(d + "part.toml", 'name = "no-todo"\ndescription = "기록에 TODO를 남기지 않는다"\nversion = 1\n'
                   'origin = "project"\ncovers = ["plan"]\nprovenance = {incident = "I001"}\n\n[[attach]]\nroles = ["record"]\n'
                   'checks = [\n  {check = "no_todo", section = "기록"},\n]\n\n[[guard]]\npattern = "\\\\bpgrep\\\\b"\n'
                   'reason = "pgrep으로 기다리지 않는다"\n')
        self.write(d + "checks.py", "from gatekit.checks import check, sec\n\n\n@check\ndef no_todo(ctx, spec):\n"
                   "    return [\"기록에 TODO가 남았다\"] if any(\"TODO\" in x for x in sec(ctx, spec)) else []\n")
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| no-todo 부품 | I001 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        r = self.gate("check-proposal", "H001", "--review")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("- 더함: no-todo", (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8"))
        self.assertEqual(self.gate("adopt", "H001", "--approved", "적용해").returncode, 0)
        self.assertEqual(self.gate("lint").returncode, 0, self.gate("lint").stdout)
        self.assertEqual(self.guard("Bash", command="pgrep -f train"), "pgrep으로 기다리지 않는다")
        self.assertEqual(self.events()[-1]["part"], "no-todo")
        self.gate("start", "--kind", "chore", "--title", "c")
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | x |"),
                  ("- 바뀐 동작:", "- 바뀐 동작: TODO"), ("- 문서 영향:", "- 문서 영향: 없음"), ("- 남은 일:", "- 남은 일: 없음"))
        self.write("src/a.py", "x = 2\n")
        self.commit("feat: a", "src", "plans")
        self.assertIn("P001 c: RECORD", self.gate("next", "P001").stdout)
        self.assertIn("기록에 TODO가 남았다", self.gate("next", "P001").stdout)
        self.assertIn("| no-todo | 2 | 0 | 0 | 2 | 0 |", self.gate("diagnose").stdout)

    def test_제안서_진단이_끝난_계획에_새_검사를_돌려_새로_막히는_계획을_보인다(self):
        self.git("checkout", "-q", ".gate/config.toml")
        self.gate("start", "--kind", "chore", "--title", "c")
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | x |"),
                  ("- 바뀐 동작:", "- 바뀐 동작: x"), ("- 문서 영향:", "- 문서 영향: 없음"), ("- 남은 일:", "- 남은 일: 없음"))
        self.write("src/a.py", "x = 2\n")
        self.commit("feat: a", "src", "plans")
        self.gate("next", "P001")
        self.gate("next", "P001")
        self.gate("incident", "--defect", "plan", "--plan", "P001", "--note", "변경 파일 표가 한 줄뿐이었다")
        self.gate("propose", "H001")
        self.edit(".gate/proposals/H001/parts/feature/part.toml",
                  ('  {check = "filled", section = "기록", items = ["바뀐 동작", "문서 영향", "남은 일"]},\n',
                   '  {check = "filled", section = "기록", items = ["바뀐 동작", "문서 영향", "남은 일"]},\n'
                   '  {check = "table", section = "변경 파일", min_rows = 2, only = ["chore"]},\n'))
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| 표 두 줄 | I001 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        self.gate("check-proposal", "H001")
        diag = (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8")
        self.assertIn("- P001 (chore, 사고 I001): 새로 막힘 [\"RECORD: '변경 파일' 절 표에 칸이 모두 찬 행이 2개 이상 있어야 한다"
                      "(지금 1개)\"], 더는 막히지 않음 없음", diag)


class TidyTest(Repo):
    """ml 조합의 정리 경로. 정리 전에 풀리던 참조와 항목 ID가 정리 뒤에도 남아야 한다"""

    def test_정리는_풀리던_참조와_항목을_잃으면_막고_상한을_넘으면_권한다(self):
        self.write("in.toml", '[answers]\nwork = "experiment"\nrun = "remote"\nships = "yes"\nfailure_cost = "time"\n\n'
                   '[records]\ncurrent_max = 120\nitem_id = "\\\\[(S\\\\d{3})\\\\]"\n')
        self.assertEqual(self.install("--local", "in.toml").returncode, 0)
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.write("experiments/log.csv", "id,score\nE001,0.5\nE002,0.6\n")
        self.write("progress/status.md", "---\n다음 실험: E003\n---\n\n## 단계\n\n0단계\n\n## 열린 질문\n\n"
                   "- [S001] E001이 왜 낮은가(끝남, E002에서 확인)\n- [S002] 다음 feature\n\n## 다음에 볼 것\n\n- E002 재현\n")
        self.write("progress/history.md", "# 경과\n")
        self.git("add", "experiments", "progress", ".gate/state.json")
        self.git("commit", "-qm", "docs: 기록")
        out = self.gate("records").stdout
        self.assertIn("항목 ID 2개", out)
        self.assertIn("풀리는 참조: 2개", out)
        self.assertIn("progress/status.md가", out)
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}", ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("progress/status.md 머리: 다음 실험 E003", ctx)
        self.assertIn("[기록 정리 권장] progress/status.md가", ctx)
        self.assertIn("P001 t: SURVEY", self.gate("start", "--kind", "tidy", "--title", "t").stdout)  # 단계와 관계없이 시작한다
        self.edit("experiments/plans/P001.md", ("- 정리 전 크기:", "- 정리 전 크기: 150자"), ("- 옮길 항목:", "- 옮길 항목: S001"))
        self.assertIn("P001 t: TIDY", self.gate("next", "P001").stdout)
        # 항목을 지우기만 하고 실험 기록의 행도 지웠다
        self.write("progress/status.md", "---\n다음 실험: E003\n---\n\n## 단계\n\n0단계\n\n## 열린 질문\n\n- [S002] 다음 feature\n\n"
                   "## 다음에 볼 것\n\n- E002 재현\n")
        self.write("experiments/log.csv", "id,score\nE002,0.6\n")
        self.edit("experiments/plans/P001.md", ("- 옮긴 항목:", "- 옮긴 항목: S001"))
        self.assertIn("P001 t: CONFIRM", self.gate("next", "P001").stdout)
        out = self.gate("next", "P001").stdout
        self.assertIn("정리 전에 풀리던 참조 E001가 풀리지 않는다", out)
        self.assertIn("정리 전 progress/status.md에 있던 항목 S001가 progress/status.md에도 progress/history.md에도 없다", out)
        self.write("experiments/log.csv", "id,score\nE001,0.5\nE002,0.6\n")
        self.write("progress/history.md", "# 경과\n\n- [S001] E001이 왜 낮은가(끝남, E002에서 확인)\n")
        self.assertIn("모든 상태를 지났다", self.gate("next", "P001").stdout)
        self.assertIn("| P001 | t | tidy | 끝남 |", (self.root / "experiments" / "plans" / "INDEX.md").read_text(encoding="utf-8"))

    def test_field_검사는_머리_필드가_기록의_마지막_번호_다음인지_본다(self):
        self.install("service")
        self.edit(".gate/config.toml",
                  ('  {check = "filled", section = "기록", items = ["바뀐 동작", "문서 영향", "남은 일"], part = "feature"},\n',
                   '  {check = "field", path = "docs/status.md", field = "다음 실험", '
                   'after_last = {file = "log.csv", pattern = "E(\\\\d{3})"}},\n'),
                  ('[kinds.chore]\nstates = ["IMPLEMENT", "RECORD"]', '[kinds.chore]\nstates = ["RECORD"]'))
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.write("log.csv", "E001\nE007\n")
        self.gate("start", "--kind", "chore", "--title", "c")
        self.assertIn("docs/status.md 머리의 '다음 실험' 필드가 비었다", self.gate("next", "P001").stdout)
        self.write("docs/status.md", "---\n다음 실험: E007\n---\n")
        self.assertIn("'다음 실험'가 E007인데, log.csv의 마지막 번호 다음은 8다", self.gate("next", "P001").stdout)
        self.write("docs/status.md", "---\n다음 실험: E008\n---\n")
        self.assertIn("모든 상태를 지났다", self.gate("next", "P001").stdout)


class MlTest(Repo):
    """ml 조합의 tune 경로. 결과 파일 칸, 가벼운 실행, 값 근거 숫자, 검토 해시 범위, 후보 이유 칸 상한"""
    PLAN = "experiments/plans/P001.md"

    def setUp(self):
        super().setUp()
        self.assertEqual(self.install("ml").returncode, 0)
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.write("experiments/log.csv", "id,score\nE001,0.5\n")
        self.write("docs/a.md", "x\n")
        self.write("progress/decisions.md", "# 결정\n\n## 결합 단계로 간다\n")
        self.assertEqual(self.gate("stage", "2", "--decision", "결합 단계로 간다").returncode, 0)  # new와 tune을 받는 단계
        self.git("add", "experiments", "docs", "progress", ".gate/state.json")
        self.git("commit", "-qm", "docs: 기록")
        self.fake_reviewer()

    def commit(self, msg, *paths):
        self.git("add", *paths)
        r = self.git("commit", "-qm", msg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def to_implement(self, light=None):
        """tune 계획의 PLAN을 채워 검토를 받고 IMPLEMENT에 둔다. light를 주면 '가벼운 실행' 칸에 쓴다"""
        self.assertIn("P001 t: PLAN", self.gate("start", "--kind", "tune", "--title", "t").stdout)
        self.edit(self.PLAN,
                  ("| 아이디어 행의 조건 | 구현 파일 | 함수나 위치 |\n|---|---|---|",
                   "| 아이디어 행의 조건 | 구현 파일 | 함수나 위치 |\n|---|---|---|\n| src/m.py | src/m.py | main |"),
                  ("- 기준 실험:", "- 기준 실험: E001"), ("- 판정 규칙:", "- 판정 규칙: seed 3개 평균"),
                  ("| 결과 경계 | 다음 행동 | 가리키는 항목 |\n|---|---|---|",
                   "| 결과 경계 | 다음 행동 | 가리키는 항목 |\n|---|---|---|\n| +0.001 이상 | 채택 | E001 |\n| 그 밖 | 멈춤 | E001 |"),
                  ("- 실행 위치:", "- 실행 위치: 로컬"),
                  ("- 결과 파일:", "- 결과 파일: results/a.csv, results/b_<변형>.csv, results/fold{k}.csv (fold별)"),
                  ("- 조기 종료 결과 파일:", "- 조기 종료 결과 파일: results/early.csv"),
                  ("- 예상 소요 시간과 근거:", "- 예상 소요 시간과 근거: 약 20분, 묶음 2,681개"))
        if light:
            self.edit(self.PLAN, ("- 가벼운 실행:", f"- 가벼운 실행: {light}"))
        r = self.gate("next", "P001", "--review")
        self.assertIn("P001 t: IMPLEMENT", r.stdout, r.stdout + r.stderr)

    def implement(self, code, values=("7",)):
        """코드를 커밋하고 표본 실행과 값 근거를 채운다"""
        self.write("src/m.py", code)
        self.commit("feat: m", "src")
        h = self.git("log", "-1", "--format=%h").stdout.strip()
        rows = "".join(f"\n| {v} | src/m.py | 근거 없이 정한 값 |" for v in values)
        self.edit(self.PLAN, ("- 명령:", "- 명령: python src/m.py"), ("- 커밋:", f"- 커밋: {h}"),
                  ("- 결과 요약:", "- 결과 요약: 끝까지 돌았다"),
                  ("| 값 | 쓰는 곳 | 근거 |\n|---|---|---|", "| 값 | 쓰는 곳 | 근거 |\n|---|---|---|" + rows))
        self.commit("docs: 계획", "experiments")

    def test_값_근거는_여러_줄_문자열과_첨자_속_숫자를_세지_않는다(self):
        self.to_implement()
        self.implement('"""사용법\n\nFOLDS=12346 python src/m.py\n"""\nimport sys\n\nk = sys.argv[4]\nx = 7\n', values=())
        out = self.gate("next", "P001").stdout
        self.assertIn("'값 근거' 표의 값 칸에 없는 숫자 7", out)
        self.assertNotIn("12346", out)
        self.assertNotIn("숫자 4 ", out)
        self.edit(self.PLAN, ("| 값 | 쓰는 곳 | 근거 |\n|---|---|---|", "| 값 | 쓰는 곳 | 근거 |\n|---|---|---|\n| 7 | src/m.py | x |"))
        self.assertIn("검토자 호출 1회", self.gate("next", "P001").stdout)  # 숫자 검사를 지나 IMPLEMENT 검토만 남았다

    def test_행_조건_대조표는_구현_파일_칸의_경로만_고칠_파일로_본다(self):
        code = ("import sys; sys.path.insert(0, '.gate'); from gatekit.core import plan_files, sections, CFG\n"
                "s = sections('# P\\n\\n## 행 조건 대조표\\n\\n| 아이디어 행의 조건 | 구현 파일 | 함수나 위치 |\\n|---|---|---|\\n"
                "| 학습률을 낮춘다 | src/m.py | main |\\n| src/x.py와 같은 조건 | src/n.py | f |\\n')\n"
                "print(' '.join(plan_files(s, CFG)))")
        r = run([*PY, "-c", code], self.root)
        self.assertEqual(r.stdout.split(), ["src/m.py", "src/n.py"], r.stderr)

    def test_가벼운_실행은_구현_검토를_건너뛰고_면제를_검토_기록에_남긴다(self):
        self.to_implement("예(로컬 1분, 서버 없음)")
        self.implement("x = 7\n")
        r = self.gate("next", "P001")
        self.assertIn("'가벼운 실행: 예(로컬 1분, 서버 없음)'이라 IMPLEMENT 검토를 건너뛰었다", r.stdout)
        self.assertIn("P001 t: RUN", r.stdout)
        self.assertEqual(len(self.calls()), 1)  # PLAN 검토만 불렀다
        rev = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]["review"]
        self.assertEqual((rev["IMPLEMENT"]["exempt"], rev["IMPLEMENT"]["pass"]), ("예(로컬 1분, 서버 없음)", True))
        self.assertIn("'가벼운 실행'이 '예'인데", self.prompts()[0])  # 그 주장이 맞는지는 PLAN 검토자가 본다

    def stage2(self, line):
        """2단계 정의에 한 줄을 더하고 커밋한다"""
        self.edit(".gate/config.toml", ('n = 2\nname = "결합"\n', f'n = 2\nname = "결합"\n{line}\n'))
        self.commit("harness: 단계 검사", ".gate/config.toml")

    def test_단계의_exit_검사가_모두_통과하면_단계_전환_검토를_띄운다(self):
        self.stage2('exit = [{check = "recent_closed", n = 1, kind = "tune", states = ["ABANDONED"], '
                    'item = "결정: 고른 갈래", pattern = "기각"}]')
        self.gate("start", "--kind", "tune", "--title", "a")
        self.edit(self.PLAN, ("- 고른 갈래:", "- 고른 갈래: 기각"))
        self.assertNotIn("[단계 전환 검토]", self.gate("start", "--kind", "tune", "--title", "b").stdout)
        self.gate("abandon", "P001", "--why", "w")
        self.assertIn("[단계 전환 검토] 2단계(결합)", self.gate("start", "--kind", "tune", "--title", "c").stdout)
        self.edit(self.PLAN, ("- 고른 갈래: 기각", "- 고른 갈래: 채택"))
        self.assertNotIn("[단계 전환 검토]", self.gate("start", "--kind", "tune", "--title", "d").stdout)

    def test_결정_기록의_제목으로_단계_전환_검토와_기록_정리_권장을_기한까지_끈다(self):
        self.stage2('exit = [{check = "recent_closed", n = 1, kind = "tune", states = ["ABANDONED"]}]')
        self.gate("start", "--kind", "tune", "--title", "a")
        self.gate("abandon", "P001", "--why", "w")
        self.write("progress/status.md", "x" * 10001)

        def session():
            r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}",
                    ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
            return json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[단계 전환 검토]", self.gate("start", "--kind", "tune", "--title", "b").stdout)
        self.assertIn("[기록 정리 권장]", session())
        self.assertIn("항목이 없다", self.gate("mute", "stage", "--until", "2099-01-01", "--decision", "결합을 이어 간다").stderr)
        self.write("progress/decisions.md", "# 결정\n\n## 결합 단계로 간다\n\n## 결합을 이어 간다\n")
        self.assertEqual(self.gate("mute", "stage", "--until", "2099-01-01", "--decision", "결합을 이어 간다").returncode, 0)
        self.assertEqual(self.gate("mute", "records", "--until", "2099-01-01", "--decision", "결합을 이어 간다").returncode, 0)
        self.assertNotIn("[단계 전환 검토]", self.gate("start", "--kind", "tune", "--title", "c").stdout)
        self.assertNotIn("[단계 전환 검토]", session())
        self.assertNotIn("[기록 정리 권장]", session())
        self.assertEqual(self.gate("mute", "stage", "--until", "2000-01-01", "--decision", "결합을 이어 간다").returncode, 0)
        self.assertIn("[단계 전환 검토]", self.gate("start", "--kind", "tune", "--title", "d").stdout)

    def test_단계의_require_검사를_채우지_못하면_새_계획을_막고_계획을_읽는_검사는_lint가_막는다(self):
        self.stage2('require = [{check = "field", path = "docs/a.md", field = "재현 확인"}]')
        r = self.gate("start", "--kind", "tune", "--title", "t")
        self.assertIn("2단계의 시작 조건(require)을 채우지 못해 새 계획을 막았다", r.stderr)
        self.write("docs/a.md", "---\n재현 확인: 예\n---\n")
        self.assertIn("P001 t: PLAN", self.gate("start", "--kind", "tune", "--title", "t").stdout)
        self.edit(".gate/config.toml", ('require = [{check = "field"', 'require = [{check = "filled", section = "x"}, {check = "field"'))
        self.assertIn("2단계 require: 'filled'는 계획 파일을 읽는 검사라 단계 검사에 쓸 수 없다", self.gate("lint").stdout)

    def test_부모가_가벼운_실행으로_건너뛴_코드는_이어진_계획의_검토에_넘긴다(self):
        self.to_implement("예(로컬 1분, 서버 없음)")
        self.implement("x = 7\n")
        self.assertIn("P001 t: RUN", self.gate("next", "P001").stdout)
        code = ("import sys; sys.path.insert(0, '.gate'); from gatekit.core import load; "
                "from gatekit.checks import unreviewed_parent\nf = load()\n"
                "for st in ('IMPLEMENT', 'PLAN'):\n"
                "    print(st, repr(unreviewed_parent({'p': {'from': 'P001'}, 'flow': f, 'state': st})))")
        r = run([*PY, "-c", code], self.root)
        impl, plan = r.stdout.splitlines()
        self.assertIn("# 부모 계획 P001의 검토받지 않은 코드(가벼운 실행으로 IMPLEMENT 검토를 건너뜀", impl, r.stderr)
        self.assertIn("+x = 7", impl)
        self.assertEqual(plan, "PLAN ''")  # 검토받은 상태는 넘기지 않는다

    def test_결과_파일은_틀_경로를_빼고_조기_종료_파일이_있으면_나머지_없이_넘어간다(self):
        self.to_implement()
        self.implement("x = 7\n")
        self.assertIn("P001 t: RUN", self.gate("next", "P001", "--review").stdout)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)
        out = self.gate("next", "P001").stdout
        self.assertIn("결과 파일이 없다: results/a.csv", out)
        for skipped in ("<변형>", "fold{k}", "fold별"):
            self.assertNotIn(skipped, out)
        self.write("results/early.csv", "x\n")
        out = self.gate("next", "P001").stdout
        self.assertIn("'조기 종료 결과 파일' 1개가 있어 나머지 결과 파일 1개 없이 넘어간다", out)
        self.assertIn("P001 t: RECORD", out)

    def test_결과_파일_칸에_기록_문서를_쓰면_PLAN에서_막는다(self):
        self.gate("start", "--kind", "tune", "--title", "t")
        self.edit(self.PLAN, ("- 결과 파일:", "- 결과 파일: results/a.csv, progress/status.md"))
        out = self.gate("next", "P001").stdout
        self.assertIn("결과 파일로 기록 문서를 쓸 수 없다: progress/status.md", out)
        self.assertNotIn("없다: results/a.csv", out)

    def test_실행_상태에서_다른_계획이_줄을_더하기만_한_코드_파일은_막지_않는다(self):
        self.to_implement()
        self.implement("x = 7\n")
        self.assertIn("P001 t: RUN", self.gate("next", "P001", "--review").stdout)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)
        self.write("results/early.csv", "x\n")
        # 다른 계획이 코드 상태에서 한 커밋. 이 저장소에는 그 계획이 없어 pre-commit을 건너뛴다
        self.write("src/m.py", "x = 7\ny = 2\n")
        self.git("add", "src")
        self.git("commit", "-qnm", "feat: y를 더함")
        self.assertIn("src/m.py가 바뀌었다", self.gate("next", "P001").stdout)  # 계획 번호가 없는 커밋은 누구 것인지 모른다
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.write("src/m.py", "x = 7\ny = 2\n")
        self.git("add", "src")
        self.git("commit", "-qnm", "feat: P002 y를 더함")
        out = self.gate("next", "P001").stdout
        self.assertIn("다른 계획의 커밋이 줄을 더하기만 했다", out)
        self.assertIn("P001 t: RECORD", out)

    def test_결정을_옮겨_적은_커밋이_바꾼_잠근_절은_결과_경계가_그대로일_때만_넘긴다(self):
        self.to_implement()
        self.implement("x = 7\n")
        self.assertIn("P001 t: RUN", self.gate("next", "P001", "--review").stdout)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)
        base = self.git("rev-parse", "HEAD").stdout.strip()
        blocked = "PLAN를 넘긴 뒤 '결과별 다음 행동'이 바뀌었다"

        def replan(*edits, decision="- 대체하는 결정: 결합 단계로 간다", commit=True, late=False):
            """RUN에서 계획을 고쳐 커밋하고 REPLAN까지 간 뒤의 next 출력"""
            self.git("reset", "-q", "--hard", base)
            self.write("results/early.csv", "x\n")

            def change():
                self.edit(self.PLAN, *edits)
                if decision:
                    self.edit("progress/decisions.md", ("## 결합 단계로 간다\n", f"## 결합 단계로 간다\n\n## 새 결정\n\n{decision}\n"))
                if commit:
                    self.commit("docs: 결정 전파", "experiments", "progress")
            if not late:
                change()
            self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)
            self.edit(self.PLAN, ("- log.csv 행:", "- log.csv 행: E001"), ("- 일반 원칙과의 관계:", "- 일반 원칙과의 관계: 맞음"))
            self.write("progress/ideas.md", "E001\n")
            r = self.gate("next", "P001")
            self.assertIn("P001 t: REPLAN", r.stdout, r.stdout + r.stderr)
            if late:
                time.sleep(1.1)  # 커밋 시각은 초 단위다
                change()
            return self.gate("next", "P001").stdout
        action = ("| 채택 |", "| 채택하고 결합에 넣음 |")
        out = replan(action)
        self.assertNotIn(blocked, out)
        self.assertIn(blocked, replan(action, decision=""))
        self.assertIn(blocked, replan(action, commit=False))
        self.assertIn(blocked, replan(action, late=True))
        self.assertIn(blocked, replan(action, ("+0.001 이상", "+0.0001 이상")))

        self.write("src/cfg.py", "alpha = 0.3\nbeta = 0.35\n")
        self.write("docs/note.md", "가중치 방식은 rank 평균이다\n")
        self.write("progress/decisions.md", "## 결정\n\nalpha 0.3을 0.5로 바꿨다\n")
        self.git("add", "src/cfg.py", "docs/note.md", "progress/decisions.md")
        self.git("commit", "-qnm", "chore: 값")
        self.write("probe.py", "import json, sys\nsys.path.insert(0, '.gate')\nfrom gatekit import checks, core\n"
                   "s = core.sections(open(sys.argv[1], encoding='utf-8').read())\n"
                   "print(json.dumps(checks.leftover({'s': s}, {}), ensure_ascii=False))\n")
        self.write("x.md", '## 결정\n\n- 바꾼 값: "0.3" -> "0.5"; "rank 평균" -> "점수 평균"; "gone" -> "x"\n')
        got = json.loads(run([*PY, "probe.py", "x.md"], self.root).stdout)
        self.assertEqual(len(got), 2, got)
        self.assertIn("바꾼 값 '0.3'이 남아 있다: src/cfg.py:1:alpha = 0.3.", got[0])  # 0.35는 다른 값이다
        self.assertNotIn("decisions.md", got[0])
        self.assertIn("docs/note.md:1:", got[1])
        self.write("x.md", "## 결정\n\n- 바꾼 값: 없음\n")
        self.assertEqual(json.loads(run([*PY, "probe.py", "x.md"], self.root).stdout), [])

    def test_조기_종료_파일이_있어도_서버_확인이_실패하면_막고_틀_경로는_서버에_넘기지_않는다(self):
        self.write("results/early.csv", "x\n")
        self.write("probe.py", "import json, sys\nsys.path.insert(0, '.gate')\nfrom gatekit import checks, core\n"
                   "core.CFG['remote']['host'] = 'srv'\nseen = []\n"
                   "class R:\n    returncode, stdout, stderr = 255, '', 'Connection refused'\n"
                   "def fake(args, **kw):\n    seen.append(args[-1])\n    return R()\n"
                   "core.subprocess.run = fake\n"
                   "s = core.sections('## 실행 계획\\n\\n- 결과 파일: results/a.csv, results/b_<x>.csv\\n"
                   "- 조기 종료 결과 파일: results/early.csv\\n')\n"
                   "ctx = {'s': s, 'p': {'entered': {'RUN': {'ts': 0}}}, 'state': 'RUN'}\n"
                   "print(json.dumps({'miss': checks.results(ctx, {}), 'scripts': seen}, ensure_ascii=False))\n")
        r = run([*PY, "probe.py"], self.root)
        got = json.loads(r.stdout)
        self.assertTrue(got["miss"] and got["miss"][0].startswith("(서버 확인 실패"), got)
        self.assertIn("results/a.csv", got["scripts"][0])
        self.assertNotIn("<", got["scripts"][0])

    def test_판정_경계_절은_그대로_묶고_나머지_절의_숫자는_검토_해시에서_뺀다(self):
        self.to_implement()
        self.implement("x = 7\n")
        self.edit(self.PLAN, ("seed 3개 평균", "seed 5개 평균"))
        self.assertIn("PLAN에서 검토한 계획 내용이 바뀌었다", self.gate("next", "P001").stdout)
        self.edit(self.PLAN, ("seed 5개 평균", "seed 3개 평균"), ("묶음 2,681개", "묶음 2,669개"))
        out = self.gate("next", "P001").stdout
        self.assertNotIn("PLAN에서 검토한 계획 내용이 바뀌었다", out)
        self.assertIn("검토자 호출 1회", out)  # reviewed를 지나 IMPLEMENT 검토만 남았다

    def test_검토_면제_항목은_계획_틀에_있어야_하고_바꾸면_푸는_변경으로_나온다(self):
        self.assertEqual(self.gate("lint").returncode, 0, self.gate("lint").stdout)
        text = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        self.write("bad.toml", text.replace('item = "가벼운 실행"', 'item = "싼 실행"'))
        self.assertIn("tune/IMPLEMENT: review_exempt가 가리키는 항목 '실행 계획: 싼 실행'이 계획 틀에 없다",
                      self.gate("lint", "--file", "bad.toml").stdout)
        self.gate("propose", "H001")
        self.edit(".gate/proposals/H001/parts/experiment-diff-review/part.toml", ('item = "가벼운 실행"', 'item = "예상 소요 시간과 근거"'))
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| 면제 | 없음 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        self.gate("check-proposal", "H001")
        diag = (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8")
        self.assertIn("tune/IMPLEMENT: 검토 면제 항목이 생기거나 바뀐다('실행 계획: 예상 소요 시간과 근거'이 예면 검토하지 않음)", diag)

    def test_후보_이유_칸이_상한을_넘으면_IDEATE를_넘기지_않는다(self):
        self.assertIn("P001 t: RESEARCH", self.gate("start", "--kind", "new", "--title", "t").stdout)
        self.edit(self.PLAN, ("| 읽은 문서(경로나 URL) | 읽고 얻은 것 |\n|---|---|",
                              "| 읽은 문서(경로나 URL) | 읽고 얻은 것 |\n|---|---|\n| docs/a.md | x |"),
                  ("| 지난 실험 번호 | 이번 계획과의 관계 |\n|---|---|", "| 지난 실험 번호 | 이번 계획과의 관계 |\n|---|---|\n| E001 | 기준 |"))
        self.assertIn("P001 t: IDEATE", self.gate("next", "P001").stdout)
        head = "|---|---|---|---|---|---|---|---|"
        rows = "".join(f"\n| C{i} | 표현 | 후보 {i} | 작음 | 작음 | E001 | 선택 | 짧은 이유, E001 |" for i in (1, 2))
        self.edit(self.PLAN, (head, head + rows + "\n| C3 | 범위 | 후보 3 | 작음 | 작음 | E001 | 제외 | " + "긴 이유 " * 60 + "|"))
        out = self.gate("next", "P001", "--review").stdout
        self.assertIn("'후보' 표 'C3' 행의 칸이 299자다(상한 250자)", out)
        self.edit(self.PLAN, ("긴 이유 " * 60, "E001과 같은 방식이라 뺀다. "))
        self.assertIn("P001 t: SELECT", self.gate("next", "P001", "--review").stdout)


class FeatureTest(Repo):
    """feature 경로 전체. 새 테스트는 tests/expect.txt의 패턴이 src/a.py에 있는지 본다"""
    NEW = "git grep -q -f tests/expect.txt -- src/a.py"

    def setUp(self):
        super().setUp()
        self.setup_harness()
        self.fake_reviewer()

    def commit(self, msg, *paths):
        self.git("add", *paths)
        r = self.git("commit", "-qm", msg)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def feature_to_test(self):
        """SPEC부터 IMPLEMENT까지 지나 TEST에 두고 테스트 결과 표를 채운다"""
        self.gate("start", "--kind", "feature", "--title", "f")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | 새 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"),
                  ("| 파일 | 바꿀 내용 |\n|---|---|",
                   "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | ok를 더함 |\n| tests/expect.txt | 기대값 |"),
                  ("- 새 테스트 명령:", f"- 새 테스트 명령: {self.NEW}"), ("- 테스트 명령:", f"- 테스트 명령: {self.NEW}"),
                  ("- 확인할 동작:", "- 확인할 동작: ok"), ("## 위험\n", "## 위험\n\n없음\n"))
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        self.assertIn("P001 f: TESTFIRST", self.gate("next", "P001", "--review").stdout)
        self.write("tests/expect.txt", "ok\n")
        self.commit("test: 기대값", "tests", "plans")
        self.assertIn("P001 f: IMPLEMENT", self.gate("next", "P001").stdout)
        self.write("src/a.py", "ok = 1\n")
        self.commit("feat: ok", "src")
        self.assertIn("P001 f: TEST", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("| 기준이나 동작 | 결과 |\n|---|---|", "| 기준이나 동작 | 결과 |\n|---|---|\n| ok가 있다 | 통과 |"))

    def test_REVIEW는_계획을_시작한_뒤의_diff를_주고_코드가_바뀌면_다시_검토한다(self):
        self.feature_to_test()
        self.assertIn("P001 f: REVIEW", self.gate("next", "P001").stdout)
        self.assertIn("검토자 호출 1회", self.gate("next", "P001").stdout)
        self.assertIn("P001 f: RECORD", self.gate("next", "P001", "--review").stdout)
        self.assertIn(".git/gate-review/P001.diff", self.prompts()[-1])
        self.assertNotIn("--model", self.calls()[-1]["args"])  # 코드 diff 검토는 기본 모델
        diff = (self.root / ".git" / "gate-review" / "P001.diff").read_text(encoding="utf-8")
        self.assertIn("+ok = 1", diff)
        self.assertIn("# 표에 있는데 바뀌지 않은 파일: 없음", diff)
        self.gate("back", "P001", "REVIEW", "--why", "w", "--defect", "plan")
        self.assertIn("P001 f: RECORD", self.gate("next", "P001").stdout)  # 코드가 그대로면 앞 검토를 쓴다
        self.gate("back", "P001", "IMPLEMENT", "--why", "w", "--defect", "plan")
        self.write("src/a.py", "ok = 2\n")
        self.commit("feat: ok 2", "src")
        self.assertIn("P001 f: TEST", self.gate("next", "P001").stdout)
        self.assertIn("P001 f: REVIEW", self.gate("next", "P001").stdout)
        self.assertIn("검토자 호출 1회", self.gate("next", "P001").stdout)
        self.assertIn("P001 f: RECORD", self.gate("next", "P001", "--review").stdout)
        diff = (self.root / ".git" / "gate-review" / "P001.diff").read_text(encoding="utf-8")
        self.assertIn("앞 검토를 통과한 뒤의 변경만", diff)  # 다시 검토할 때는 통과한 뒤 바뀐 코드만 준다
        self.assertIn("+ok = 2", diff)
        self.assertNotIn("+ok = 1", diff)

    def test_검토자는_context_파일의_발췌를_받는다(self):
        self.edit(".gate/config.toml",
                  ("[states.SPEC]\n", '[states.SPEC]\ncontext = ["docs/notes.md", "docs/small.md"]\n'),
                  ("{plan}의 '요구사항', '수용 기준', '범위 밖' 절을 검토한다.",
                   "{plan}의 '요구사항', '수용 기준', '범위 밖' 절을 검토한다. 먼저 발췌 {context}를 읽는다."))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: context").returncode, 0)
        filler = "\n".join(f"채움 줄 {i} " + "x" * 80 for i in range(120))
        self.write("docs/notes.md", f"# 노트\n\n## 결정 A\n\n결정 A의 첫 줄이다.\n{filler}\n\n## 결정 B\n\n- P001이 쓰는 줄\n{filler}\n")
        self.write("docs/small.md", "작은 파일 전문\n")
        self.feature_to_test()
        ctx = (self.root / ".git" / "gate-review" / "P001-SPEC-context.md").read_text(encoding="utf-8")
        self.assertIn(".git/gate-review/P001-SPEC-context.md", next(p for p in self.prompts() if "발췌" in p))
        for want in ("## 결정 A", "결정 A의 첫 줄이다.", "- P001이 쓰는 줄", "## docs/small.md (전문)", "작은 파일 전문"):
            self.assertIn(want, ctx)
        self.assertNotIn("채움 줄 5 ", ctx)

    def test_발췌는_대체된_원장_항목을_제목만_남기고_오래된_제목을_뺀다(self):
        self.edit(".gate/config.toml",
                  ("[states.SPEC]\n", '[states.SPEC]\ncontext = ["docs/decisions.md"]\n'),
                  ("{plan}의 '요구사항', '수용 기준', '범위 밖' 절을 검토한다.",
                   "{plan}의 '요구사항', '수용 기준', '범위 밖' 절을 검토한다. 먼저 발췌 {context}를 읽는다."))
        cfg = (self.root / ".gate" / "config.toml").read_text(encoding="utf-8")
        rec = ('ledgers = ["docs/decisions.md"]\nsupersedes = "^- 대체하는 결정:"\nsuperseded = "^- 대체됨:"\n'
               'context_recent = 3\n')
        cfg = cfg.replace("[records]\n", "[records]\n" + rec, 1) if "[records]\n" in cfg else cfg + "\n[records]\n" + rec
        self.write(".gate/config.toml", cfg)
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: context").returncode, 0)
        filler = "x" * 7000
        entries = [f"## 2026-01-0{i} 결정 {i}\n\n- 결정: 결정 {i}의 결정 줄이다.\n" for i in range(1, 7)]
        entries[4] += '- 대체하는 결정: 2026-01-01 "결정 1"의 순서.\n'
        entries[2] += "- 대체됨: 2026-01-06 결정 6\n"
        self.write("docs/decisions.md", "# 결정\n\n" + "\n".join(entries) + f"\n<!-- {filler} -->\n")
        self.feature_to_test()
        ctx = (self.root / ".git" / "gate-review" / "P001-SPEC-context.md").read_text(encoding="utf-8")
        self.assertIn("## 2026-01-01 결정 1 (대체됨: 2026-01-05 결정 5", ctx)
        self.assertIn("## 2026-01-03 결정 3 (대체됨: - 대체됨: 2026-01-06 결정 6", ctx)
        self.assertNotIn("결정 1의 결정 줄", ctx)
        self.assertNotIn("2026-01-02 결정 2", ctx)  # 인용되지 않았고 최근 제목 3개 밖이다
        self.assertIn("결정 6의 결정 줄", ctx)
        self.assertIn("인용되지 않은 앞 제목", ctx)

    def test_검토자는_상태별_모델과_추론_단계로_부르고_다시_검토한_비용을_쌓는다(self):
        self.feature_to_test()
        spec = next(c["args"] for c in self.calls() if "'요구사항', '수용 기준', '범위 밖' 절을 검토한다" in c["prompt"])
        for flag in ("--model sonnet", "--effort high", "--strict-mcp-config", "--disable-slash-commands"):
            self.assertIn(flag, " ".join(spec))
        self.gate("back", "P001", "SPEC", "--why", "w", "--defect", "plan")
        self.edit("plans/P001.md", ("ok를 둔다.", "ok를 1로 둔다."))
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        rev = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]["review"]
        self.assertEqual((rev["SPEC"]["calls"], rev["SPEC"]["spent"], rev["SPEC"]["model"]), (2, 1.0, "sonnet/high"))
        self.assertIn("| feature | SPEC | 2 | 1.0 | 1.00 | sonnet/high |", self.gate("diagnose").stdout)

    def test_같은_상태_검토가_연달아_FAIL하면_구조_점검을_지시하고_통과하면_센_수를_지운다(self):
        self.gate("start", "--kind", "feature", "--title", "f")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | 새 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"))
        self.reviewer_says(False, ["[결함] 경계 사례가 없다"])
        for old, new in (("ok를", "ok1을"), ("ok1을", "ok2를")):
            out = self.gate("next", "P001", "--review").stdout
            self.assertNotIn("연달아", out)
            self.edit("plans/P001.md", (old, new))
        out = self.gate("next", "P001", "--review").stdout
        self.assertIn("SPEC 검토가 연달아 3번 FAIL했다", out)
        self.assertIn("위 지적만 고쳐서 다시 넘긴다", out)
        self.assertIn("적용하고 바꾼 것을 보고한다", out)  # approval 기본값 auto는 묻지 않는다
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}",
                ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        ctx = json.loads(r.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("[하네스 점검 권장] P001 SPEC 검토가 연달아 3번 FAIL했다", ctx)
        self.assertIn("묻지 않고 evolve skill로 진단해", ctx)
        self.reviewer_says(True)
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        rev = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]["review"]
        self.assertEqual((rev["SPEC"]["fails"], rev["SPEC"]["calls"]), (0, 4))
        self.assertNotIn("연달아", self.gate("diagnose").stdout)

    def test_연달아_FAIL한_뒤의_검토는_앞_지적만_보고_새로_찾은_지적은_알리고_넘긴다(self):
        self.gate("start", "--kind", "feature", "--title", "f")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | 새 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"))
        self.reviewer_says(False, ["[참고] 경계 사례가 없다"])
        for _ in range(3):  # 세 번까지는 참고로 적어도 막는다
            self.assertEqual(self.gate("next", "P001", "--review").returncode, 1)
            self.assertNotIn("앞 검토 지적이 고쳐졌는지만 판정", self.prompts()[-1])
        self.reviewer_says(False, ["[결함] 확인 방법이 없다", "[참고] 다른 경계 사례"])
        self.assertEqual(self.gate("next", "P001", "--review").returncode, 1)
        self.assertIn("앞 검토 지적이 고쳐졌는지만 판정", self.prompts()[-1])
        self.reviewer_says(False, ["[참고] 또 다른 경계 사례"])
        out = self.gate("next", "P001", "--review").stdout
        self.assertIn("앞 검토 지적: [결함] 확인 방법이 없다", self.prompts()[-1])
        self.assertNotIn("다른 경계 사례", self.prompts()[-1])
        self.assertIn("SPEC 검토에 참고 지적만 남아 넘겼다: [참고] 또 다른 경계 사례", out)
        self.assertIn("P001 f: PLAN", out)

    def test_PLAN에서_고친_수용_기준은_SPEC으로_돌아가지_않고_PLAN_검토를_받는다(self):
        self.feature_to_test()
        self.edit("plans/P001.md", ("ok를 둔다.", "no를 둔다."))
        self.assertIn("SPEC를 넘긴 뒤 '요구사항'이 바뀌었다", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("no를 둔다.", "ok를 둔다."), ("| ok가 있다 |", "| ok가 하나 있다 |"))
        self.assertIn("PLAN를 넘긴 뒤 '수용 기준'이 바뀌었다", self.gate("next", "P001").stdout)
        self.gate("back", "P001", "PLAN", "--why", "w", "--defect", "plan")
        self.assertIn("P001 f: TESTFIRST", self.gate("next", "P001", "--review").stdout)
        self.assertIn("P001 f: IMPLEMENT", self.gate("next", "P001").stdout)
        self.assertIn("P001 f: TEST", self.gate("next", "P001").stdout)
        self.assertNotIn("바뀌었다", self.gate("next", "P001").stdout)

    def test_통과한_계획을_고치면_통과한_원문과의_diff로_바뀐_곳만_다시_본다(self):
        self.feature_to_test()
        spec = "'요구사항', '수용 기준', '범위 밖' 절을 검토한다"
        self.assertIn("이번 검토에서 빠진 것을 모두 한 번에 낸다", next(p for p in self.prompts() if spec in p))
        review = self.root / ".git" / "gate-review"
        self.assertIn("ok를 둔다.", (review / "P001-SPEC-passed.md").read_text(encoding="utf-8"))
        self.gate("back", "P001", "SPEC", "--why", "w", "--defect", "plan")
        self.edit("plans/P001.md", ("ok를 둔다.", "ok를 1로 둔다."))
        self.reviewer_says(False, ["1의 근거가 없다"])
        self.assertIn("검토: 1의 근거가 없다", self.gate("next", "P001", "--review").stdout)
        prompt = self.prompts()[-1]
        self.assertIn(".git/gate-review/P001-SPEC-change.diff", prompt)
        self.assertIn("바뀌지 않은 내용에는 결과 해석을 바꿀 결함만 낸다", prompt)
        self.assertNotIn("이번 검토에서 빠진 것을 모두", prompt)
        diff = (review / "P001-SPEC-change.diff").read_text(encoding="utf-8")
        self.assertIn("-ok를 둔다.", diff)
        self.assertIn("+ok를 1로 둔다.", diff)
        self.reviewer_says(True)  # 변경 검토가 FAIL한 뒤에는 그 지적을 넘기는 재검토다
        self.edit("plans/P001.md", ("ok를 1로 둔다.", "ok를 1로 둔다. 기존 값과 같다."))
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        self.assertIn("이 검토는 재검토다", self.prompts()[-1])
        self.assertIn("1의 근거가 없다", self.prompts()[-1])
        self.assertIn("기존 값과 같다.", (review / "P001-SPEC-passed.md").read_text(encoding="utf-8"))
        self.gate("back", "P001", "SPEC", "--why", "w", "--defect", "plan")  # 통과한 원문이 없는 옛 기록은 첫 검토다
        (review / "P001-SPEC-passed.md").unlink()
        self.edit("plans/P001.md", ("기존 값과 같다.", "기존 값과 같고 바꾸지 않는다."))
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        self.assertIn("이번 검토에서 빠진 것을 모두 한 번에 낸다", self.prompts()[-1])

    def test_검토_지적의_결함과_형식_표시를_세어_부품_성적에_낸다(self):
        self.feature_to_test()
        self.assertIn("[결함](고치지 않으면 실행 결과, 판정, 비교가 틀려지는 것)", self.prompts()[0])
        self.gate("back", "P001", "SPEC", "--why", "w", "--defect", "plan")
        self.edit("plans/P001.md", ("ok를 둔다.", "ok를 1로 둔다."))
        self.reviewer_says(False, ["[결함] 1의 근거가 없다", "[형식] 출처 표기가 없다", " [형식] 문구가 다르다"])
        self.gate("next", "P001", "--review")
        self.reviewer_says(False, ["[형식] 줄 끝이 다르다"])
        self.gate("next", "P001", "--review")
        rev = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]["review"]
        self.assertEqual((rev["SPEC"]["defects"], rev["SPEC"]["formats"]), (1, 3))
        out = self.gate("diagnose").stdout.split("## 부품 성적")[1]
        self.assertIn("| 검토 비용(USD) | 결함 지적 | 형식 지적 |", out)
        self.assertRegex(out, r"\| feature \|[^\n]* \| 1 \| 3 \|\n")

    def test_formats_block을_끄면_형식_지적만_남은_FAIL은_넘기고_결함이_있으면_막는다(self):
        self.edit(".gate/config.toml", ("[review]\n", "[review]\nformats_block = false\n"))
        self.commit("harness: 형식 지적", ".gate/config.toml")
        self.gate("start", "--kind", "feature", "--title", "f")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | 새 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"))
        self.reviewer_says(False, ["[결함] 기준이 모호하다", "[형식] 출처 표기가 없다"])
        self.assertIn("검토: [결함] 기준이 모호하다", self.gate("next", "P001", "--review").stdout)
        self.reviewer_says(False, ["[형식] 출처 표기가 없다"])
        out = self.gate("next", "P001", "--review").stdout
        self.assertIn("SPEC 검토에 형식 지적만 남아 넘겼다: [형식] 출처 표기가 없다", out)
        self.assertIn("P001 f: PLAN", out)

    def test_수용_기준마다_테스트_결과가_있어야_하고_막힌_이유가_진단에_남는다(self):
        self.feature_to_test()
        self.edit("plans/P001.md", ("| ok가 있다 | 통과 |", "| ok | 통과 |"))
        r = self.gate("next", "P001")
        self.assertEqual(r.returncode, 1)
        self.assertIn("'수용 기준' 표의 'ok가 있다'가 '테스트 결과' 표 첫 칸에 없다", r.stdout)
        self.assertIn("| feature | TEST | '수용 기준' 표의 'ok가 있다'가", self.gate("diagnose").stdout)
        self.edit("plans/P001.md", ("| ok | 통과 |", "| ok가  있다 | 통과 |"))
        self.assertIn("P001 f: REVIEW", self.gate("next", "P001").stdout)

    def test_제안서_진단에_빼거나_푸는_변경이_나온다(self):
        self.assertEqual(self.gate("propose", "H001").returncode, 0)
        self.edit(".gate/proposals/H001/parts/test-first/part.toml", ('code = true\nedit = "tests"', "code = true"))
        self.edit(".gate/proposals/H001/parts/feature/part.toml",
                  ('  {check = "covers", section = "테스트 결과", from = "수용 기준", only = ["feature"]},\n', ""))
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| covers 빼기 | 없음 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        self.gate("check-proposal", "H001")
        diag = (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8")
        self.assertIn("## 부품 변경\n\n- 고침: feature\n- 고침: test-first\n", diag)
        self.assertIn("- feature/TEST: 검사 covers(section=테스트 결과, from=수용 기준, only=['feature'])가 빠지거나 바뀐다",
                      diag)
        self.assertIn("- feature/TESTFIRST: 테스트 파일만 고치는 제한이 풀린다", diag)
        self.assertNotIn("bugfix/REPRO", diag)

    def test_제안서_진단에_project_review_remote_설정을_푸는_변경이_나온다(self):
        self.gate("propose", "H001")
        self.edit(".gate/proposals/H001/parts/feature/part.toml",
                  ('code = ["src/*", "app/*",', 'code = ["app/*",'),
                  ('unreviewed = ["테스트 결과",', 'unreviewed = ["요구사항", "테스트 결과",'),
                  ('tools = "Read,Grep,Glob"\n', 'tools = "Read,Grep,Glob,Bash"\nmodel = "haiku"\ncontext_full = 9000\n'),
                  ('effort = "high"', 'effort = "low"'), ('stop_states = ["RECORD"]', "stop_states = []"))
        self.write(".gate/proposals/H001/local.toml", '[answers]\nwork = "service"\n\n[project]\nmax_visits = 9\n')
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| 설정 | 없음 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        self.gate("check-proposal", "H001")
        diag = (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8")
        for line in ("[project] code: src/*가 빠진다", "[project] unreviewed: 요구사항가 늘어난다",
                     "[project] max_visits: 3에서 9로 커진다", "[project] stop_states: RECORD가 빠진다",
                     "[review] tools: Bash가 늘어난다", "[review] model: 기본에서 haiku로 낮아진다",
                     "[review] effort: high에서 low로 낮아진다", "[review] context_full: 바뀐 설정(6000에서 9000)"):
            self.assertIn(line, diag)

    def test_제안서_재검토는_앞_지적만_넘기고_형식_지적만_남으면_formats_block에_따라_넘긴다(self):
        self.git("checkout", "-q", ".gate/config.toml")
        self.gate("propose", "H001")
        self.edit(".gate/proposals/H001/parts/chore/part.toml", ("max_files = 5", "max_files = 4"))
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| chore 상한 4 | 없음 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        self.reviewer_says(False, ["[결함] 근거가 없다"])
        self.assertIn("검토: [결함] 근거가 없다", self.gate("check-proposal", "H001", "--review").stdout)
        self.assertIn("이번 검토에서 빠진 것을 모두 한 번에 낸다", self.prompts()[-1])
        self.edit(".gate/proposals/H001.md", ("| 없음 |", "| P001 |"))
        self.reviewer_says(False, ["[형식] 출처가 없다"])
        self.assertEqual(self.gate("check-proposal", "H001", "--review").returncode, 1)
        self.assertIn("이 검토는 재검토다", self.prompts()[-1])
        self.assertIn("앞 검토 지적: [결함] 근거가 없다", self.prompts()[-1])
        state = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["proposals"]["H001"]["fails"], 2)
        self.edit(".gate/config.toml", ("[review]\n", "[review]\nformats_block = false\n"))  # 지금 구조의 설정을 따른다
        self.edit(".gate/proposals/H001.md", ("| P001 |", "| P001 기록 |"))
        r = self.gate("check-proposal", "H001", "--review")
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_제안서의_사용자_결정_인용은_guard가_세션_입력에서_확인해야_검토자가_근거로_받는다(self):
        self.git("checkout", "-q", ".gate/config.toml")
        self.gate("propose", "H001")
        shutil.rmtree(self.root / ".gate" / "proposals" / "H001" / "parts" / "diff-review")
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 사용자 결정\n\n- \"하네스 극도로 간소화해\" (2026-11-19)\n\n"
                   "## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| diff-review를 뺀다 | 사용자 결정 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        log = self.root / "t.jsonl"

        def guard(*prompts):
            rows = [{"type": "user", "message": {"content": p}} for p in prompts]
            rows.append({"type": "user", "isMeta": True, "message": {"content": "하네스 극도로 간소화해"}})
            log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
            cmd = "python -X utf8 .gate/gate.py check-proposal H001 --review"
            r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                    json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "transcript_path": str(log)}),
                    ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
            return r.stdout

        self.assertIn("이 세션의 사용자 입력에 없다: 하네스 극도로 간소화해", guard("다른 말"))
        self.reviewer_says(False, ["[결함] 근거가 없다"])
        self.gate("check-proposal", "H001", "--review")
        self.assertIn("사용자 입력에서 확인되지 않았다", self.prompts()[-1])
        self.assertEqual(guard("구조 바꿔. 하네스  극도로 간소화해 문서가 제일 중요해", "진행해"), "")
        self.reviewer_says(True)
        self.assertEqual(self.gate("check-proposal", "H001", "--review").returncode, 0)
        self.assertIn("hook이 이번 세션의 사용자 입력에 있는 것을 확인했다", self.prompts()[-1])

    def test_제안서로_부품을_빼면_adopt가_부품과_lock과_구조를_함께_바꾼다(self):
        self.git("checkout", "-q", ".gate/config.toml")
        self.gate("propose", "H001")
        shutil.rmtree(self.root / ".gate" / "proposals" / "H001" / "parts" / "diff-review")
        self.write(".gate/proposals/H001.md", "# H001 x\n\n## 바꾸는 것\n\n| 바꾸는 것 | 근거 |\n|---|---|\n| REVIEW 빼기 | 없음 |\n\n"
                   "## 진행 중인 계획\n\n없음\n")
        r = self.gate("check-proposal", "H001", "--review")
        self.assertEqual(r.returncode, 0, r.stdout)
        diag = (self.root / ".gate" / "proposals" / "H001.diag.md").read_text(encoding="utf-8")
        self.assertIn("- 뺌: diff-review", diag)
        self.assertIn("- feature: 상태 REVIEW가 빠진다", diag)
        self.edit(".gate/proposals/H001/parts/chore/part.toml", ("max_files = 5", "max_files = 6"))
        self.assertIn("검토 뒤 바뀌었다", self.gate("adopt", "H001", "--approved", "적용해").stderr)
        self.edit(".gate/proposals/H001/parts/chore/part.toml", ("max_files = 6", "max_files = 5"))
        r = self.gate("adopt", "H001", "--approved", "적용해")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        gate = self.root / ".gate"
        cfg = PT.tomllib.loads((gate / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(cfg["version"], 2)
        self.assertNotIn("REVIEW", cfg["states"])
        self.assertFalse((gate / "parts" / "diff-review").exists())
        self.assertNotIn("diff-review", json.loads((gate / "parts.lock").read_text(encoding="utf-8")))
        self.assertTrue((gate / "history" / "v1.toml").exists())
        self.assertEqual(self.gate("lint").returncode, 0, self.gate("lint").stdout)
        self.assertIn("- diff-review: ", self.gate("parts").stdout.split("쓰지 않는 라이브러리 부품")[1])

    def test_먼저_쓴_테스트를_고치면_표에_적어야_하고_구현한_뒤에도_TESTFIRST를_다시_지난다(self):
        self.feature_to_test()
        self.gate("back", "P001", "PLAN", "--why", "w", "--defect", "plan")
        self.assertIn("P001 f: TESTFIRST", self.gate("next", "P001", "--review").stdout)
        self.assertIn("P001 f: IMPLEMENT", self.gate("next", "P001").stdout)  # 같은 테스트로 실패를 확인했다
        self.write("tests/expect.txt", "o\n")
        self.commit("test: 기대값을 바꿈", "tests")
        self.assertIn("P001 f: TEST", self.gate("next", "P001").stdout)
        r = self.gate("next", "P001")
        self.assertIn("tests/expect.txt는 TESTFIRST를 넘긴 뒤 고치거나 지운 테스트 파일이다", r.stdout)
        self.edit("plans/P001.md", ("| 파일 | 고친 이유 |\n|---|---|", "| 파일 | 고친 이유 |\n|---|---|\n| tests/expect.txt | 패턴을 줄임 |"))
        self.assertIn("P001 f: REVIEW", self.gate("next", "P001").stdout)
        self.gate("back", "P001", "PLAN", "--why", "w", "--defect", "plan")
        self.gate("next", "P001", "--review")
        r = self.gate("next", "P001")  # 테스트가 바뀌어 실패를 다시 확인해야 한다
        self.assertIn("실패해야 하는데 종료 코드가 0", r.stdout)

    def test_진행_메모는_할_일과_함께_보이고_상태를_넘기면_비운다(self):
        self.gate("start", "--kind", "feature", "--title", "f")
        self.assertNotIn("진행 메모", self.gate("status").stdout)
        plan = self.root / "plans" / "P001.md"
        self.edit("plans/P001.md", ("- 실패한 시도와 이유:", "- 실패한 시도와 이유:\n  - 캐시를 껐지만 느렸다"), ("- 정한 것:", "- 정한 것: A로 한다"))
        out = self.gate("status").stdout
        self.assertIn("  진행 메모:\n    - 실패한 시도와 이유:\n      - 캐시를 껐지만 느렸다\n    - 정한 것: A로 한다\n", out)
        self.assertNotIn("다음 할 일:", out)
        session = run([*PY, str(PLUGIN / "hooks" / "run.py"), "session"], self.root, "{}", ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertIn("캐시를 껐지만 느렸다", json.loads(session.stdout)["hookSpecificOutput"]["additionalContext"])
        self.gate("next", "P001")  # 넘어가지 못하면 남는다
        self.assertIn("캐시를 껐지만", plan.read_text(encoding="utf-8"))
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | 새 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"), ("- 다음 할 일:", "- 다음 할 일: " + "가" * 2000))
        self.assertIn("…(전문은 계획 파일)", self.gate("status").stdout)
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        self.assertTrue(plan.read_text(encoding="utf-8").endswith("## 진행 메모\n\n- 실패한 시도와 이유:\n- 정한 것:\n- 다음 할 일:\n"))
        self.assertIn("ok를 둔다.", plan.read_text(encoding="utf-8"))
        self.edit("plans/P001.md", ("- 정한 것:\n", ""))  # 메모는 통과 조건이 아니다
        self.assertNotIn("진행 메모", self.gate("next", "P001").stdout)


class SoloTest(Repo):
    def test_혼자_만드는_앱은_검토_없이_계획을_넘기고_구현하며_계획을_바꾸면_막고_끝에_문서를_검토한다(self):
        r = self.install("solo")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.fake_reviewer()
        self.gate("start", "--kind", "work", "--title", "w")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok가 있다 | grep |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"),
                  ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | ok를 더함 |"))
        self.assertIn("P001 w: IMPLEMENT", self.gate("next", "P001").stdout)
        self.assertEqual(self.calls(), [])  # 계획은 검토자 없이 절 검사만 받는다
        self.write("src/a.py", "ok = 1\n")
        self.git("add", "src", "plans")
        self.assertEqual(self.git("commit", "-qm", "feat: ok").returncode, 0)
        self.edit("plans/P001.md", ("ok를 둔다.", "ok와 no를 둔다."))
        self.assertIn("PLAN를 넘긴 뒤 '요구사항'이 바뀌었다", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("ok와 no를 둔다.", "ok를 둔다."))
        self.assertIn("P001 w: RECORD", self.gate("next", "P001").stdout)
        self.edit("plans/P001.md", ("- 바뀐 동작:", "- 바뀐 동작: ok"), ("- 확인한 곳:", "- 확인한 곳: 검사. grep 출력"),
                  ("- 고친 문서:", "- 고친 문서: 없음"), ("- 남은 일:", "- 남은 일: 없음"))
        self.assertIn("검토자 호출 1회", self.gate("next", "P001").stdout)
        self.assertIn("모든 상태를 지났다", self.gate("next", "P001", "--review").stdout)
        self.assertIn("문서 정합성", "".join(self.prompts()) + (self.root / ".gate" / "config.toml").read_text(encoding="utf-8"))


    def test_기능_표는_가장_높은_확인과_그_뒤에_끝난_계획을_보이고_정하지_않은_값은_막는다(self):
        self.assertEqual(self.install("solo").returncode, 0)
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.fake_reviewer()
        for n, (feature, seen, bad) in enumerate((("편집기", "기기. S25에서 봤다", "기기에서 봤다"), ("편집기", "검사", "grep 출력"),
                                                  ("편집기", "화면, 에뮬레이터", ""), ("홈", "화면", "")), 1):
            pid = f"P{n:03d}"
            self.gate("start", "--kind", "chore", "--title", "t", "--feature", feature)
            self.edit(f"plans/{pid}.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | x |"),
                      ("- 바뀐 동작:", "- 바뀐 동작: a"), ("- 확인한 곳:", f"- 확인한 곳: {bad or seen}"),
                      ("- 고친 문서:", "- 고친 문서: 없음"), ("- 남은 일:", f"- 남은 일: 할 일{n}"))
            self.write("src/a.py", f"a = {n}\n")
            self.git("add", "src", "plans")
            self.assertEqual(self.git("commit", "-qm", "feat: a").returncode, 0)
            self.assertIn("RECORD", self.gate("next", pid).stdout)
            if bad:
                self.assertIn("'확인한 곳'은 안 함, 검사, 화면, 기기 가운데 하나로 시작한다", self.gate("next", pid, "--review").stdout)
                self.edit(f"plans/{pid}.md", (bad, seen))
            self.assertIn("모든 상태를 지났다", self.gate("next", pid, "--review").stdout)
        self.gate("start", "--kind", "chore", "--title", "t", "--feature", "편집기")
        index = (self.root / "plans" / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("| 편집기 | P005 | P003 | 기기 P001, 그 뒤 끝난 계획 2개 | 할 일3 |", index)
        self.assertIn("| 홈 | 없음 | P004 | 화면 P004 | 할 일4 |", index)


class TeamTest(Repo):
    """함께 쓰는 저장소. 원격 하나와 복제본 둘(A는 self.root)로 본다"""

    def setUp(self):
        super().setUp()
        r = self.install("service", "--answer", "team=yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.write(".gitignore", "/.gate/library/\n/.gate/state.json\n/.gate/scorecard.json\n/plans/INDEX.md\n")
        self.git("add", ".gitignore")
        self.git("commit", "-qm", "chore: ignore")
        self.git("add", ".gate", ".githooks")
        r = self.git("commit", "-qm", "harness: install")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.a, d = self.root, Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        self.remote = d / "remote.git"
        run(["git", "clone", "-q", "--bare", str(self.a), str(self.remote)], d)
        self.git("remote", "add", "origin", str(self.remote))
        self.branch = self.git("branch", "--show-current").stdout.strip()
        self.git("fetch", "-q", "origin")
        self.git("branch", "-q", "-u", f"origin/{self.branch}")
        self.b = d / "b"
        run(["git", "clone", "-q", "-c", "core.autocrlf=false", str(self.remote), str(self.b)], d)
        self.use(self.b)
        self.git("config", "user.name", "b")
        self.git("config", "user.email", "b@example.com")
        r = self.install("--update")  # 받은 뒤 한 번 돌리는 명령
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.git("config", "core.hooksPath").stdout.strip(), ".githooks")
        self.assertTrue((self.b / ".gate" / "state.json").exists())
        self.assertEqual(self.git("status", "--porcelain").stdout, "")
        self.use(self.a)

    def use(self, root):
        self.root = root

    def base(self, a="1000", b="2000"):
        for root, n in ((self.a, a), (self.b, b)):
            run(["git", "config", "gate.base", n], root)

    def chore(self, pid, path):
        r = self.gate("start", "--kind", "chore", "--title", path)
        self.assertIn(f"{pid} {path}: IMPLEMENT", r.stdout, r.stdout + r.stderr)
        self.edit(f"plans/{pid}.md", ("| 파일 | 바꿀 내용 |\n|---|---|", f"| 파일 | 바꿀 내용 |\n|---|---|\n| {path} | x |"),
                  ("- 바뀐 동작:", "- 바뀐 동작: a"), ("- 문서 영향:", "- 문서 영향: 없음"), ("- 남은 일:", "- 남은 일: 없음"))
        self.write(path, f"# {pid}\n")
        self.commit(f"feat: {pid}")

    def commit(self, msg, ok=True):
        self.git("add", "-A")
        r = self.git("commit", "-qm", msg)
        self.assertEqual(r.returncode == 0, ok, r.stdout + r.stderr)
        return r.stdout + r.stderr

    def sync(self):
        r = self.git("pull", "-q", "--no-rebase", "--no-edit")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        r = self.git("push", "-q")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_두_사람의_계획은_충돌_없이_합쳐지고_동료의_계획은_내_편집을_열지_않는다(self):
        r = self.gate("start", "--kind", "chore", "--title", "x")
        self.assertIn("git config gate.base 1000", r.stdout + r.stderr)
        self.base()
        self.chore("P1001", "src/a.py")
        self.use(self.b)
        self.chore("P2001", "src/b.py")
        self.use(self.a)
        self.sync()
        self.use(self.b)
        self.sync()
        self.use(self.a)
        self.sync()
        for root, mine, other, path in ((self.a, "P1001", "P2001", "src/b.py"), (self.b, "P2001", "P1001", "src/a.py")):
            self.use(root)
            out = self.gate("status").stdout
            self.assertIn(mine, out)
            self.assertNotIn(other, out)
            self.assertNotIn(other, self.gate("status", "--line").stdout)
            self.assertIsNotNone(self.guard("Write", file_path=str(root / path)))
            self.write(path, "x\n")
            self.assertIn("절에 없는 파일이다", self.commit("feat: x", ok=False))
            self.git("reset", "-q", "--hard")
            self.assertIn(f"{other}가 없다", self.gate("next", other).stderr)
            self.assertIn("RECORD", self.gate("next", mine).stdout)
            self.assertIn("모든 상태를 지났다", self.gate("next", mine).stdout)
            self.commit(f"docs: {mine} 완료")
        self.sync()
        self.use(self.a)
        self.sync()
        self.gate("status")
        index = (self.a / "plans" / "INDEX.md").read_text(encoding="utf-8")
        self.assertIn("| P1001 | src/a.py | chore | 끝남 |", index)
        self.assertIn("| P2001 | src/b.py | chore | 끝남 |", index)
        self.assertEqual(self.git("status", "--porcelain").stdout, "")
        self.assertIn("P1002 n: IMPLEMENT", self.gate("start", "--kind", "chore", "--title", "n", "--from", "P2001").stdout)

    def test_충돌을_푼_합치는_커밋은_막지_않고_번호_구간이_같으면_계획_파일이_충돌한다(self):
        self.base()
        self.chore("P1001", "src/same.py")
        self.sync()
        self.use(self.b)
        self.chore("P2001", "src/same.py")
        self.git("pull", "-q", "--no-rebase", "--no-edit")
        self.assertIn("AA src/same.py", self.git("status", "--porcelain").stdout)
        self.write("src/same.py", "both\n")
        self.write("src/other.py", "동료의 다른 파일\n")
        self.commit("merge")
        self.assertEqual(len(self.git("log", "-1", "--format=%p").stdout.split()), 2)
        self.git("push", "-q")
        self.use(self.a)
        self.git("pull", "-q", "--no-rebase", "--no-edit")
        self.base("3000", "3000")
        self.chore("P3001", "src/c.py")
        self.sync()
        self.use(self.b)
        self.chore("P3001", "src/d.py")
        self.git("pull", "-q", "--no-rebase", "--no-edit")
        self.assertIn("AA plans/P3001.md", self.git("status", "--porcelain").stdout)

    def test_shared를_켜고_끄면_내_계획이_옮겨지고_상태_파일은_직접_쓰지_못한다(self):
        self.base()
        self.chore("P1001", "src/a.py")
        f, state = self.a / ".gate" / "plans" / "P1001.json", self.a / ".gate" / "state.json"
        plan = json.loads(f.read_text(encoding="utf-8"))
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["plans"], {})
        self.assertIsNotNone(self.guard("Edit", file_path=str(f)))
        self.assertIsNotNone(self.guard("Bash", command="rm .gate/plans/P1001.json"))
        self.assertIsNotNone(self.guard("Bash", command="rm .g*/plans/*"))
        self.assertIsNone(self.guard("Bash", command="git add .gate/plans && cat .gate/plans/P1001.json"))
        self.write(".gate/plans/P2001.json", json.dumps({**plan, "owner": "b@example.com"}))
        self.edit(".gate/config.toml", ("shared = true", "shared = false"))
        self.assertIn("RECORD", self.gate("next", "P1001").stdout)
        self.assertEqual(list(json.loads(state.read_text(encoding="utf-8"))["plans"]), ["P1001"])
        self.assertEqual([x.name for x in f.parent.iterdir()], ["P2001.json"])
        self.edit(".gate/config.toml", ("shared = false", "shared = true"))
        self.assertEqual(self.gate("hold", "P1001", "--quote", "오늘은 여기서 멈춰 줘").returncode, 0)
        self.assertEqual(json.loads(f.read_text(encoding="utf-8"))["state"], "RECORD")
        self.assertEqual(json.loads(state.read_text(encoding="utf-8"))["plans"], {})
        r = run([*PY, str(PLUGIN / "scripts" / "install.py"), "--update", "--target", str(self.a)], self.a)
        self.assertNotIn("P2001", r.stdout)


class DocReviewTest(Repo):
    def test_문서_정합성_검토는_기록_상태에서_변경_diff와_문서_diff와_문서_목록을_받는다(self):
        r = self.install("service", "--answer", "docs=yes")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("  doc-review:", r.stdout.split("뺀 부품")[0])
        self.git("add", ".gate", ".githooks")
        self.git("reset", "-q", ".gate/state.json")
        self.git("commit", "-qm", "harness: install")
        self.git("add", ".gate/state.json")
        self.git("commit", "-qm", "chore: state")
        self.fake_reviewer()
        self.gate("start", "--kind", "chore", "--title", "t")
        self.edit("plans/P001.md",
                  ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 새 파일 |"),
                  ("- 바뀐 동작:", "- 바뀐 동작: a"), ("- 문서 영향:", "- 문서 영향: docs/a.md"), ("- 남은 일:", "- 남은 일: 없음"))
        self.write("src/a.py", "a = 1\n")
        self.write("docs/a.md", "a는 1이다\n")
        self.git("add", "src", "docs", "plans")
        self.assertEqual(self.git("commit", "-qm", "feat: a").returncode, 0)
        self.assertIn("P001 t: RECORD", self.gate("next", "P001").stdout)
        self.assertIn("검토자 호출 1회", self.gate("next", "P001").stdout)
        self.assertIn("모든 상태를 지났다", self.gate("next", "P001", "--review").stdout)
        self.assertIn("프로젝트 문서 README.md, CLAUDE.md, docs/ 가운데", self.prompts()[-1])
        self.assertIn("--model", self.calls()[-1]["args"])
        diff = (self.root / ".git" / "gate-review" / "P001.diff").read_text(encoding="utf-8")
        self.assertIn("+a = 1", diff)
        self.assertIn("# 문서 diff", diff)
        self.assertIn("+a는 1이다", diff)


class StatuslineTest(Repo):
    """statusline 켜기와 끄기. 설정 폴더는 CLAUDE_CONFIG_DIR로 임시 폴더를 쓴다"""

    def setUp(self):
        super().setUp()
        self.cfg = self.root / "cfg"
        self.cfg.mkdir()
        self.env = ENV | {"CLAUDE_CONFIG_DIR": str(self.cfg)}

    def statusline(self, *args, script=PLUGIN / "scripts" / "statusline.py", stdin=None):
        return run([*PY, str(script), *args], self.root, stdin, self.env)

    def settings(self):
        return json.loads((self.cfg / "settings.json").read_text(encoding="utf-8"))

    def test_켜면_앞_statusline_아래에_계획_줄을_붙이고_끄면_되돌린다(self):
        self.setup_harness()
        self.gate("start", "--kind", "chore", "--title", "로그인 세션 만료 수정")
        self.write("cfg/settings.json", json.dumps({"statusLine": {"type": "command", "command": "echo dash", "padding": 0}}))
        self.assertIn("꺼짐 (지금 statusLine: echo dash)", self.statusline("--check").stdout)
        self.assertIn("앞 명령(echo dash)의 출력 아래에", self.statusline("--install").stdout)
        copy = self.cfg / "stagegate-statusline.py"
        self.assertEqual(self.settings()["statusLine"], {"type": "command", "padding": 0,
                                                         "command": f'python -X utf8 "{copy.as_posix()}"'})
        self.assertTrue((self.cfg / "settings.json.bak").exists())
        self.assertIn("켜짐 (앞 명령: echo dash)", self.statusline("--check").stdout)
        out = self.statusline(script=copy, stdin=json.dumps({"workspace": {"project_dir": str(self.root)}})).stdout
        lines = out.splitlines()
        self.assertEqual(lines[0].strip(), "dash")
        self.assertIn("로그인 세션 만료 수정\x1b[0m  ", lines[1])  # 제목만 굵게 칠한다
        self.assertNotIn("P001", lines[1])
        self.assertIn("IMPLEMENT", lines[1])
        out = self.statusline(script=copy, stdin=json.dumps({"cwd": str(self.cfg)})).stdout
        self.assertEqual([x.strip() for x in out.splitlines()], ["dash"])  # 하네스가 없는 폴더는 앞 명령 출력만
        self.assertIn("앞 명령(echo dash)으로 되돌렸다", self.statusline("--uninstall").stdout)
        self.assertEqual(self.settings()["statusLine"], {"type": "command", "command": "echo dash", "padding": 0})
        self.assertFalse(copy.exists())

    def test_status_line을_쓸_수_없는_예전_엔진이면_상태_파일을_직접_읽어_그린다(self):
        self.setup_harness()
        self.gate("start", "--kind", "chore", "--title", "가" * 30)
        self.assertTrue(self.gate("status", "--line").stdout.startswith("가" * 23 + "…  "))
        self.write(".gate/gate.py", "import sys\nsys.exit('error: unrecognized arguments: --line')\n")
        out = self.statusline(stdin=json.dumps({"cwd": str(self.root)})).stdout
        self.assertIn("가" * 23 + "…\x1b[0m  ", out)
        self.assertNotIn("P001", out)
        self.assertIn("IMPLEMENT", out)
        self.assertIn("RECORD", out)

    def test_앞_statusline이_없으면_켤_때_새로_적고_끌_때_지운다(self):
        self.statusline("--install")
        self.assertIn("stagegate-statusline.py", self.settings()["statusLine"]["command"])
        self.assertIn("이미 켜져 있다", self.statusline("--install").stdout)
        self.statusline("--uninstall")
        self.assertNotIn("statusLine", self.settings())


class GuardTest(Repo):
    def setUp(self):
        super().setUp()
        self.setup_harness()

    def path(self, rel):
        return str(self.root / rel)

    def test_코드_상태인_계획이_없으면_코드_편집을_막는다(self):
        self.assertIn("코드를 고치는 상태인 계획이 없어", self.guard("Write", file_path=self.path("src/a.py")))
        self.assertIn("셸로 src/b.py를 쓰는 것을 막았다", self.guard("Bash", command="echo 1 > src/b.py"))
        self.assertIsNone(self.guard("Write", file_path=self.path("docs/a.md")))

    def test_코드_상태인_계획의_변경_파일_표에_적은_파일만_열린다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.assertIn("'변경 파일' 절에 없어", self.guard("Write", file_path=self.path("src/a.py")))
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 새 파일 |"))
        self.assertIsNone(self.guard("Write", file_path=self.path("src/a.py")))
        self.assertIn("지금 열린 파일: src/a.py", self.guard("Write", file_path=self.path("src/other.py")))
        self.assertIn("'변경 파일' 절에 없어", self.guard("Bash", command="echo 1 > src/other.py"))

    def test_테스트만_쓰는_상태에서는_테스트_파일만_고치고_커밋한다(self):
        self.gate("start", "--kind", "bugfix", "--title", "b")
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|",
                                    "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 고침 |\n| tests/test_a.py | 재현 |"))
        self.assertIn("테스트만 쓰는 상태(P001 REPRO)", self.guard("Write", file_path=self.path("src/a.py")))
        self.assertIn("테스트만 쓰는 상태(P001 REPRO)", self.guard("Bash", command="echo 1 > src/b.py"))
        self.assertIsNone(self.guard("Write", file_path=self.path("tests/test_a.py")))
        self.write("src/a.py", "a = 2\n")
        self.write("tests/test_a.py", "x\n")
        self.git("add", "src", "tests", "plans")
        r = self.git("commit", "-qm", "test: 재현")
        self.assertIn("src/a.py: P001 REPRO에서는 테스트 파일만 커밋한다", r.stdout + r.stderr)
        self.git("reset", "-q", "src/a.py")
        self.assertEqual(self.git("commit", "-qm", "test: 재현").returncode, 0)

    def test_구조_파일과_상태_파일과_git_hook은_직접_쓰지_못한다(self):
        for rel in (".gate/config.toml", ".gate/gatekit/core.py", ".gate/state.json", ".githooks/pre-commit",
                    ".git/config"):
            self.assertIsNotNone(self.guard("Edit", file_path=self.path(rel)), rel)
        self.assertIsNotNone(self.guard("Bash", command="echo x >> .gate/config.toml"))

    def test_상태_파일은_gate_명령과_읽기만_허용한다(self):
        self.assertIsNone(self.guard("Bash", command="python -X utf8 .gate/gate.py status"))
        self.assertIsNone(self.guard("Bash", command="cat .gate/state.json"))
        self.assertIsNone(self.guard("Bash", command="git add .gate/state.json"))
        self.assertIsNotNone(self.guard("Bash", command="python -c \"open('.gate/state.json', 'w')\""))

    def test_읽기_명령과_gate_명령은_이을_수_있고_쓰기는_막는다(self):
        for cmd in ("python -X utf8 .gate/gate.py status && echo ok",
                    "cd sub && wc -l .gate/state.json 2>/dev/null; git log -1 -- .gate/state.json",
                    "grep -n '\"P0[12]\"' .gate/state.json | tail -3",
                    "git commit -m \"docs: .gate/state.json 설명; a | b\" && python -X utf8 .gate/gate.py status 2>&1 | head"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("cat .gate/state.json > x", "echo '{}' > .gate/state.json",
                    "grep x .gate/state.json | awk '{print > \"y\"}'", "cat .gate/state.json & rm x",
                    "echo \"$(python -c 1)\" .gate/state.json",
                    "python -X utf8 .gate/gate.py status && python -c \"import json\""):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def test_상태와_무관한_명령은_gate_명령과_이을_수_있고_폴더를_옮긴_뒤의_쓰기는_막는다(self):
        root, gate = self.root.as_posix(), "python -X utf8 .gate/gate.py status"
        for cmd in (f"npx tsc --noEmit; {gate}", f"cd src && df -h && cd .. && {gate}", f"sed -n '1,$p' docs/a.md\n{gate}",
                    f"npm test > out.log 2>&1; {gate} | head", f"Set-Location {root}; {gate}",
                    f'python -X utf8 "{root}/.gate/gate.py" status', f"cd {root} && npx tsc && {gate}",
                    "git add .gate && git reset -q .gate/state.json; curl -s localhost:8081"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("cd .gate && rm state.json", f"{gate}; cd .gate; rm -rf .", f"{gate}; cd .g* && rm -rf .",
                    f"(cd .gate && rm -r parts); {gate}", "ls .gate/state.json | xargs rm", "f=.gate/state.json; rm $f",
                    "cd .gate && rm st*", f"{gate}; rm .githooks/pre-commit", f"rm {root}/.gate/state.json; ls",
                    f"{gate}\nrm .gate/state.json", f"{gate} && bash x.sh", f"npx tsc & {gate}",
                    f"rm \"it's\" $f 'x'; {gate}", f"echo 1 > {root}/src/a.py"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def test_hook_설정을_읽거나_문서에_적는_명령은_우회로_보지_않는다(self):
        for cmd in ("git config core.hooksPath; ls", "git config --get core.hooksPath 2>/dev/null || true",
                    "cat >> docs/a.md <<'E'\ncore.hooksPath와 --no-verify\nE\nls"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("git config core.hooksPath x", "git config --unset core.hooksPath", "git -c core.hooksPath= commit -m x",
                    "git commit --no-verify -m x", "cat <<'E' | bash\ngit commit --no-verify\nE",
                    "cat > a <<'E'\nx\nE\ngit commit -n -m x"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def test_glob으로_가리킨_상태_파일과_엔진_폴더를_다루는_셸_명령을_막는다(self):
        for cmd in ("python -c \"import json\" .gate/state*.json", "rm .gate/st?te.json", "cp -r .gate/gatekit /tmp/e",
                    "rm .gate/gatekit/core.py", "python -c \"open('.gate/gatekit/core.py', 'w')\"", "rm -rf .gate",
                    "cp src/a.py .gate/gatekit/x.py"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("cat .gate/state*.json", "ls .gate/*", "sed -n 1,5p .gate/gatekit/core.py", "python src/core.py"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)

    def test_따옴표_속_정규식과_heredoc_속_경로와_복사할_원본은_막지_않는다(self):
        for cmd in ("env | sed 's/=.*/=set/'", "python - <<'E'\nimport re\nprint(re.sub('<.*?>', '', 'x'))\nE",
                    "python - <<'E'\ns = 'a > b, src/a.py는 그대로 둔다'\nE", "cp src/a.py out/a.txt",
                    "sed -n 1,5p .gate/GATE.md; ls .gate 2>/dev/null"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("rm -rf .*", "cp out/a.txt src/a.py", "cp out/a.txt 'src/a.py' && ls", "cat > src/a.py <<'E'\nx\nE",
                    "python - <<'E' > src/a.py\nprint(1)\nE"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def test_색인에서만_지우는_git_rm은_엔진과_상태_파일에도_허용한다(self):
        for cmd in ("git rm -r -q --cached .gate/gatekit .gate/library .gate/gate.py",
                    "git rm --cached .gate/state.json && git status --short"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("git rm -r .gate/gatekit", "git rm --cached .gate/state.json && rm .gate/state.json",
                    "git rm .gate/gatekit/core.py -- '--cached'"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def user_approval(self):
        """승인 방식을 user로 바꾼다(기본은 auto)"""
        self.edit(".gate/config.toml", ("[project]\n", '[project]\napproval = "user"\n'))

    def test_다른_명령에_이은_adopt도_승인_문장을_본다(self):
        self.user_approval()
        cmd = 'echo x && python -X utf8 .gate/gate.py adopt H001 --approved "그대로 적용해"'
        self.assertIn("이번 턴 사용자 입력에 없다", self.guard("Bash", command=cmd))

    def remote(self):
        """[remote]를 켜고 chore 계획의 코드를 커밋해 둔다(테스트 설정의 chore IMPLEMENT는 실행 상태다)"""
        self.edit(".gate/config.toml", ("[review]", '[remote]\nhost = "srv"\nexec_states = ["RECORD"]\n\n[review]'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: remote").returncode, 0)
        self.gate("start", "--kind", "chore", "--title", "t")
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | 새 파일 |"))
        self.write("src/a.py", "a = 1\n")
        self.git("add", "src", "plans")
        self.assertEqual(self.git("commit", "-qm", "feat: a").returncode, 0)

    def test_ssh로_저장소_코드를_그_자리에서_돌리면_실행_기록을_본다(self):
        self.remote()
        for cmd in ("ssh srv 'cd ~/p && python -X utf8 src/a.py --fold 0'", "ssh srv \"python -m src.a\"",
                    "ssh srv 'bash src/chain.sh'"):
            self.assertIn("ssh로 저장소 코드", self.guard("Bash", command=cmd), cmd)
        for cmd in ("ssh srv 'nvidia-smi; tail -5 ~/p/log'", "ssh srv 'cd ~/p && source src/lib.sh && watch_x log'",
                    "python -X utf8 src/a.py"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)
        self.assertEqual(self.gate("run", "P001", "--eta", "23:59", "--basis", "b").returncode, 0)
        self.assertIsNone(self.guard("Bash", command="ssh srv 'cd ~/p && python -X utf8 src/a.py'"))
        self.write("src/a.py", "a = 2\n")
        self.assertIn("커밋하지 않은 코드", self.guard("Bash", command="ssh srv 'python src/a.py'"))

    def test_sample_states_상태에서는_표본_경로가_든_ssh_실행만_열린다(self):
        self.remote()
        self.edit(".gate/config.toml", ('exec_states = ["RECORD"]',
                                        'exec_states = ["RECORD"]\nsample_states = ["IMPLEMENT"]\n'
                                        'sample_pattern = "(?i)\\\\bresults/p\\\\d+_sample\\\\b"'))
        self.git("add", ".gate/config.toml")
        self.assertEqual(self.git("commit", "-qm", "harness: sample").returncode, 0)
        self.assertIsNone(self.guard("Bash", command="ssh srv 'cd ~/p && python src/a.py --out results/P001_sample'"))
        self.assertIsNone(self.guard("Bash", command="ssh srv 'bash results/p001_sample/run.sh && python -m src.a'"))
        r = self.guard("Bash", command="ssh srv 'python src/a.py --out results/main'")
        self.assertIn("ssh로 저장소 코드", r)
        self.assertIn("sample_pattern", r)
        self.write("src/a.py", "a = 3\n")
        self.assertIn("커밋하지 않은 코드", self.guard("Bash", command="ssh srv 'python src/a.py --out results/p001_sample'"))

    def test_stop은_PreToolUse_hook이_막은_명령을_띄운_것으로_세지_않는다(self):
        self.remote()
        cmd = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ssh srv 'nohup python src/a.py &'"}}
        answer = {"type": "assistant", "message": {"content": [{"type": "text", "text": "띄웠다"}]}}

        def stop(result):
            rows = [{"type": "user", "message": {"content": "실험을 띄워"}},
                    {"type": "assistant", "message": {"content": [cmd]}},
                    {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", **result}]}}, answer]
            log = self.root / "t.jsonl"
            log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
            r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "stop"], self.root,
                    json.dumps({"transcript_path": str(log), "session_id": f"s{len(result)}"}),
                    ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
            return r.stdout
        self.assertIn("서버 작업을 띄웠는데", stop({"content": "started"}))
        blocked = stop({"content": "PreToolUse:Bash hook error: 실행 상태이고 gate run 기록이 없어", "is_error": True})
        self.assertNotIn("서버 작업을 띄웠는데", blocked)
        code_mode = stop({"content": "Permission denied for Bash: 실행 상태이고 gate run 기록이 없어", "is_error": True})
        self.assertNotIn("서버 작업을 띄웠는데", code_mode)  # Code Mode 코드 안에서 막힌 호출

    def hook(self, event, rows, **inp):
        """대화 기록 rows를 두고 hook을 부른 출력"""
        log, sid = self.root / "t.jsonl", uuid.uuid4().hex
        self.addCleanup((Path(tempfile.gettempdir()) / f"gatekit_stop_{sid}.json").unlink, missing_ok=True)
        log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
        return run([*PY, str(PLUGIN / "hooks" / "run.py"), event], self.root,
                   json.dumps({"transcript_path": str(log), "session_id": sid, **inp}),
                   ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout

    def test_stop은_사용자가_멈춘_뒤_새_입력이_올_때까지_계획_상태로_막지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
        cmd = {"type": "tool_use", "id": "g1", "name": "Bash", "input": {"command": "python .gate/gate.py status P001"}}
        rows = [{"type": "user", "message": {"content": "이어서 해"}}, {"type": "assistant", "message": {"content": [cmd]}}]

        def denied(text):
            return {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "g1", "is_error": True,
                                                             "content": text}]}}
        done = {"type": "user", "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>\n<task-id>a1</task-id>\n</task-notification>"}}
        no = "The user doesn't want to proceed with this tool use. The tool use was rejected."
        stay = "P001 t가 RECORD에 머물러 있다"
        self.assertIn(stay, self.hook("stop", rows))
        self.assertIn(stay, self.hook("stop", [*rows, done]))
        self.assertNotIn(stay, self.hook("stop", [*rows, denied(no), done]))
        stopped = {"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}
        self.assertNotIn(stay, self.hook("stop", [*rows, stopped, done]))
        self.assertIn(stay, self.hook("stop", [*rows, denied(no + " the user said:\n기록부터 해"), done]))
        self.assertIn(stay, self.hook("stop", [*rows, denied("PreToolUse:Bash hook error: x"), done]))
        self.assertIn(stay, self.hook("stop", [*rows, denied(no), {"type": "user", "message": {"content": "계속해"}}, rows[1]]))

    def test_인용_확인은_작업_중간에_보낸_메시지를_읽고_사용자가_쓰지_않은_글은_읽지_않는다(self):
        def queued(text, kind="human", mode="prompt"):
            return {"type": "attachment", "attachment": {"type": "queued_command", "prompt": text, "commandMode": mode,
                                                         "origin": {"kind": kind}}}

        def ok(*rows):
            cmd = 'python -X utf8 .gate/gate.py delegate --quote "알아서 정해" --until 2099-01-01'
            return self.hook("guard", [{"type": "user", "message": {"content": "시작해"}}, *rows], tool_name="Bash",
                             tool_input={"command": cmd}) == ""
        said = {"type": "user", "message": {"content": "이건 알아서 정해"}}
        skill = {"type": "user", "isMeta": True, "message": {"content": [{"type": "text", "text": "Base directory for this skill"}]}}
        self.assertTrue(ok(queued("이건 알아서 정해")))
        self.assertTrue(ok(said, skill))  # skill 본문이 붙어도 같은 턴이다
        self.assertFalse(ok(said, {"type": "user", "message": {"content": "다음 거 해"}}))
        summary = {"type": "user", "isCompactSummary": True, "message": {"content": "앞 요약: 이건 알아서 정해"}}
        self.assertFalse(ok(summary))  # 대화 압축 요약은 사용자가 쓴 글이 아니고 턴을 나누지도 않는다
        self.assertTrue(ok(said, {**summary, "message": {"content": "요약"}}))
        self.assertFalse(ok(queued("이건 알아서 정해", kind="peer")))
        self.assertFalse(ok(queued("이건 알아서 정해", kind="task-notification", mode="task-notification")))
        self.assertFalse(ok({**said, "isMeta": True, "origin": {"kind": "peer"}}))

    def test_stop은_백그라운드_서브에이전트가_도는_동안_커밋하지_않은_코드를_막지_않는다(self):
        self.write("src/a.py", "a = 5\n")
        edit = {"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": str(self.root / "src" / "a.py")}}
        spawn = {"type": "tool_use", "id": "a1", "name": "Agent", "input": {"prompt": "구현해", "run_in_background": True}}
        rows = [{"type": "user", "message": {"content": "고쳐"}},
                {"type": "assistant", "message": {"content": [edit]}},
                {"type": "user", "message": {"content": "이어서 서브에이전트에 맡겨"}},
                {"type": "assistant", "message": {"content": [spawn]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a1",
                                                          "content": "Async agent launched successfully.\nagentId: abc123"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "돌리는 중"}]}}]
        done = {"type": "user", "message": {"content": "<task-notification>\n<task-id>abc123</task-id>\n"
                                                       "<status>completed</status>\n</task-notification>"}}

        def stop(rows):
            log = self.root / "t.jsonl"
            log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")
            return run([*PY, str(PLUGIN / "hooks" / "run.py"), "stop"], self.root,
                       json.dumps({"transcript_path": str(log), "session_id": f"s{len(rows)}"}),
                       ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout
        running = stop(rows)
        self.assertNotIn("커밋하지 않은 변경이 있다", running)
        self.assertIn("서브에이전트가 아직 돌고 있다", running)
        self.assertIn("커밋하지 않은 변경이 있다", stop([*rows, done, rows[-1]]))

    def test_stop은_백그라운드_서브에이전트가_도는_동안_계획_상태로_막지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
        cmd = {"type": "tool_use", "id": "g1", "name": "Bash", "input": {"command": "python .gate/gate.py status P001"}}
        rows = [{"type": "user", "message": {"content": "서브에이전트에 맡겨"}}, {"type": "assistant", "message": {"content": [cmd]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "a1",
                                                          "content": "Async agent launched successfully.\nagentId: abc123"}]}}]
        done = {"type": "user", "origin": {"kind": "task-notification"},
                "message": {"content": "<task-notification>\n<task-id>abc123</task-id>\n</task-notification>"}}
        stay = "P001 t가 RECORD에 머물러 있다"
        running = self.hook("stop", rows)
        self.assertNotIn(stay, running)
        self.assertIn("P001 t가 RECORD인데 백그라운드 서브에이전트가 아직 돌고 있다", running)
        self.assertIn(stay, self.hook("stop", [*rows, done]))

    def test_잠금은_명령이_도는_동안만_막고_명령이_꺼지면_바로_풀린다(self):
        code = ("import sys, time\nsys.path.insert(0, '.gate')\nfrom gatekit.core import Lock\n"
                "with Lock():\n    print('locked', flush=True)\n    time.sleep(60)\n")
        holder = subprocess.Popen([*PY, "-c", code], cwd=self.root, stdout=subprocess.PIPE, text=True, env=ENV)
        try:
            self.assertEqual(holder.stdout.readline().strip(), "locked")
            r = self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
            self.assertIn("다른 gate 명령이 진행 중이다", r.stderr)
        finally:
            holder.kill()
            holder.communicate()
        self.assertTrue((self.root / ".git" / "gate.lock").exists())
        r = self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stop은_Code_Mode_코드_안에서_시작한_계획의_상태_파일도_본다(self):
        cmd = "python -X utf8 .gate/gate.py start --kind chore --title t"
        r = self.gate("start", "--kind", "chore", "--title", "t")
        self.assertRegex(r.stdout, r"(?m)^P001 ")
        # Code Mode 코드 안의 호출은 대화 기록에 도구 호출로 남지만 결과 본문은 비어 있다
        at = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
        repl = {"type": "tool_use", "id": "r1", "name": "REPL", "input": {"code": "await $`" + cmd + "`"}}
        inner = {"type": "tool_use", "id": "repl_1", "name": "Bash", "input": {"command": cmd}}
        rows = [{"type": "user", "timestamp": at, "message": {"content": "계획을 시작해"}},
                {"type": "assistant", "message": {"content": [repl]}},
                {"type": "assistant", "message": {"content": [inner]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "repl_1", "content": ""}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "r1", "content": "ok"}]}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "시작했다"}]}}]
        log = self.root / "t.jsonl"
        log.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in rows) + "\n", encoding="utf-8")

        def hook(event, sid, **inp):
            r = run([*PY, str(PLUGIN / "hooks" / "run.py"), event], self.root,
                    json.dumps({"session_id": sid, "transcript_path": str(log), **inp}),
                    ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        sid = f"t{uuid.uuid4().hex}"
        for name in (f"gatekit_tools_{sid}.jsonl", f"gatekit_stop_{sid}.json"):
            self.addCleanup((Path(tempfile.gettempdir()) / name).unlink, missing_ok=True)
        self.assertNotIn(".gate/state.json", hook("stop", sid))  # 새 번호는 출력에만 있다
        self.assertEqual(hook("record", sid, tool_name="Bash", tool_input={"command": cmd},
                              tool_response={"stdout": r.stdout}), "")
        self.assertNotIn(".gate/state.json", hook("stop", f"x{sid}"))  # 다른 세션의 기록은 세지 않는다
        self.assertIn(".gate/state.json", hook("stop", sid))

    def test_hook을_끄는_명령은_막고_메시지_속_단어는_막지_않는다(self):
        for cmd in ("git commit --no-verify -m x", "git commit -n -m x", "git commit -m 'x' -n",
                    "git commit -nm 'x'", "git config core.hooksPath /dev/null"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)
        for cmd in ("git commit -m \"fix: handle -n flag and -run option\"", "git commit -am 'docs: --no-verify 설명'",
                    "git commit --message=\"chore: -n\"", "git status"):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)

    def test_adopt는_승인_문장이_이번_턴_입력에_있어야_한다(self):
        self.user_approval()
        log = self.root / "t.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"content": "H001 그대로 적용해"}}) + "\n", encoding="utf-8")
        cmd = 'python -X utf8 .gate/gate.py adopt H001 --approved "{}"'
        self.assertIsNotNone(self.guard("Bash", command=cmd.format("그대로 적용해")))  # 대화 기록이 없을 때
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd.format("그대로 적용해")},
                            "transcript_path": str(log)}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertEqual(r.stdout.strip(), "")
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd.format("전부 승인")},
                            "transcript_path": str(log)}), ENV | {"CLAUDE_PROJECT_DIR": str(self.root)})
        self.assertIn("이번 턴 사용자 입력에 없다", r.stdout)

    def test_진입_상한_승인은_이번_턴_입력이나_기한_안의_위임_문장이어야_한다(self):
        log = self.root / "t.jsonl"
        log.write_text(json.dumps({"type": "user", "message": {"content": "그래 한 번 더 해. 남은 건 알아서 해"}}) + "\n",
                       encoding="utf-8")

        def guard(cmd):
            return run([*PY, str(PLUGIN / "hooks" / "run.py"), "guard"], self.root,
                       json.dumps({"tool_name": "Bash", "tool_input": {"command": cmd}, "transcript_path": str(log)}),
                       ENV | {"CLAUDE_PROJECT_DIR": str(self.root)}).stdout
        back = 'python -X utf8 .gate/gate.py back P001 IMPLEMENT --why w --defect plan --approved "{}"'
        self.assertEqual(guard(back.format("한 번 더 해")), "")
        self.assertIn("이번 턴 사용자 입력에 없", guard(back.format("계속해")))
        self.assertIn("이번 턴 사용자 입력에 없", guard('python -X utf8 .gate/gate.py next P001 --approved "계속해"'))
        self.assertIn("이번 턴 사용자 입력에 없", guard('python -X utf8 .gate/gate.py delegate --quote "다 맡길게" --until 2099-01-01'))
        self.assertEqual(guard('python -X utf8 .gate/gate.py delegate --quote "알아서 해" --until 2099-01-01'), "")
        self.assertEqual(self.gate("delegate", "--quote", "알아서 해", "--until", "2099-01-01").returncode, 0)
        log.write_text(json.dumps({"type": "user", "message": {"content": "다음 거 해"}}) + "\n", encoding="utf-8")
        self.assertEqual(guard('python -X utf8 .gate/gate.py next P001 --approved "알아서 해"'), "")
        self.assertEqual(self.gate("delegate", "--quote", "알아서 해", "--until", "2000-01-01").returncode, 0)
        self.assertIn("위임 문장", guard('python -X utf8 .gate/gate.py next P001 --approved "알아서 해"'))

    def test_승인_방식이_auto면_adopt에_승인_문장이_없어도_된다(self):
        for cmd in ("python -X utf8 .gate/gate.py adopt H001", 'echo x && python -X utf8 .gate/gate.py adopt H001'):
            self.assertIsNone(self.guard("Bash", command=cmd), cmd)

    def test_gate가_나오지_않는_heredoc은_gate_명령과_이을_수_있다(self):
        ok = "python -X utf8 - <<'EOF'\np = 'plans/P001.md'\nprint(p)\nEOF\npython -X utf8 .gate/gate.py status"
        self.assertIsNone(self.guard("Bash", command=ok))
        for cmd in ("python -X utf8 - <<'EOF'\nopen('.gate/state.json', 'w')\nEOF\npython -X utf8 .gate/gate.py status",
                    "python -X utf8 - <<'EOF'\nimport gatekit\nEOF\npython -X utf8 .gate/gate.py status",
                    "python -X utf8 - <<'EOF'\nx = 1\nEOF\necho '{}' > .gate/state.json"):
            self.assertIsNotNone(self.guard("Bash", command=cmd), cmd)

    def test_검토_해시는_unreviewed의_bullet_항목과_표_칸을_뺀다(self):
        code = ("import sys; sys.path.insert(0, '.gate'); from gatekit.core import plan_hash, CFG\n"
                "cfg = {**CFG, 'project': CFG['project'] | {'unreviewed': ['실행 계획: 예상 소요 시간과 근거', '대조표[3]']}}\n"
                "a = '# P\\n\\n## 실행 계획\\n\\n- 결과 파일: x\\n- 예상 소요 시간과 근거: 약 1시간\\n\\n## 대조표\\n\\n"
                "| 조건 | 파일 | 함수 |\\n|---|---|---|\\n| c | a.py | f |\\n'\n"
                "b = a.replace('약 1시간', '표본 측정으로 세 시간').replace('| f |', '| g |')\n"
                "c = a.replace('결과 파일: x', '결과 파일: y').replace('a.py', 'b.py')\n"
                "print(plan_hash(a, cfg) == plan_hash(b, cfg), plan_hash(a, cfg) == plan_hash(c, cfg))")
        r = run([*PY, "-c", code], self.root)
        self.assertEqual(r.stdout.split(), ["True", "False"], r.stderr)


# 검토자 대신 쓰는 codex. exec의 JSON 이벤트를 흉내 낸다. .result에 read가 false면 파일을 읽지 않은 것처럼 답한다
FAKE_CODEX = '''import json, os, sys
prompt = sys.stdin.buffer.read().decode("utf-8")
with open(os.environ["GATE_FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps({"prompt": prompt, "args": sys.argv[1:]}) + "\\n")
res = os.environ["GATE_FAKE_LOG"] + ".result"
out = json.load(open(res, encoding="utf-8")) if os.path.exists(res) else {"pass": True, "missing": []}
read = out.pop("read", True)
print(json.dumps({"type": "thread.started", "thread_id": "t1"}))
if read:
    print(json.dumps({"type": "item.completed", "item": {"type": "command_execution", "exit_code": 0}}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(out)}}))
'''


class CodexTest(Repo):
    """Codex의 hook 입력(턴 번호, apply_patch, 서브에이전트)과 codex 검토자"""

    def setUp(self):
        super().setUp()
        self.setup_harness()
        self.sid = f"c{uuid.uuid4().hex}"
        for name in (f"gatekit_tools_{self.sid}.jsonl", f"gatekit_stop_{self.sid}.json"):
            self.addCleanup((Path(tempfile.gettempdir()) / name).unlink, missing_ok=True)

    def hook(self, event, turn="t1", cwd=None, **inp):
        r = run([*PY, str(PLUGIN / "hooks" / "run.py"), event, "codex"], cwd or self.root,
                json.dumps({"session_id": self.sid, "turn_id": turn, "transcript_path": None, **inp}), ENV)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def patch(self, *lines, **kw):
        text = "\n".join(["*** Begin Patch", *lines, "*** End Patch"])
        return self.hook("guard", tool_name="apply_patch", tool_input={"command": text}, **kw)

    def bash(self, cmd, event="guard", **kw):
        return self.hook(event, tool_name="Bash", tool_input={"command": cmd}, **kw)

    def test_패치가_바꾸는_파일을_모두_본다(self):
        self.assertIn("코드를 고치는 상태인 계획이 없어 src/a.py", self.patch("*** Update File: src/a.py", "@@", "-a", "+b"))
        self.assertEqual(self.patch("*** Add File: docs/x.md", "+x"), "")
        self.gate("start", "--kind", "chore", "--title", "t")
        self.edit("plans/P001.md", ("| 파일 | 바꿀 내용 |\n|---|---|", "| 파일 | 바꿀 내용 |\n|---|---|\n| src/a.py | x |"))
        self.assertEqual(self.patch("*** Update File: src/a.py", "@@", "-a", "+b"), "")
        for lines in (["*** Update File: src/a.py", "@@", "-a", "+b", "*** Add File: src/b.py", "+b"],
                      ["*** Delete File: src/b.py"], ["*** Update File: src/a.py", "*** Move to: src/b.py"]):
            self.assertIn("src/b.py는 코드를 고치는 상태인 계획의", self.patch(*lines), lines)
        self.assertIn("하네스 구조 파일", self.patch("*** Update File: .gate/config.toml", "@@", "-a", "+b"))
        self.assertIn("src/b.py", self.bash("apply_patch <<'EOF'\n*** Begin Patch\n*** Add File: src/b.py\n+b\n*** End Patch\nEOF"))
        (self.root / "src" / "sub").mkdir()  # 하위 폴더에서 연 세션
        self.assertIn("src/sub/c.py", self.patch("*** Add File: c.py", "+c", cwd=self.root / "src" / "sub"))

    def test_상태_파일과_세션_기록을_셸로_쓰지_못한다(self):
        for cmd in ("echo 1 > .gate/state.json", f"echo x >> $env:TEMP/gatekit_tools_{self.sid}.jsonl"):
            self.assertIn("상태는", self.bash(cmd), cmd)

    def test_인용은_이번_턴에_사용자가_쓴_글에서만_찾는다(self):
        cmd = 'python -X utf8 .gate/gate.py delegate --quote "알아서 정해" --until 2099-01-01'
        self.assertIn("이번 턴 사용자 입력에 없다", self.bash(cmd))
        self.hook("prompt", turn="s1", agent_id="a1", prompt="이건 알아서 정해")  # 서브에이전트에 넘긴 지시문
        self.assertIn("이번 턴 사용자 입력에 없다", self.bash(cmd, turn="s1"))
        self.hook("prompt", prompt="이건  알아서 정해")
        self.assertEqual(self.bash(cmd), "")
        self.assertIn("이번 턴 사용자 입력에 없다", self.bash(cmd, turn="t2"))

    def test_stop은_이번_턴에_다룬_계획과_커밋하지_않은_코드로_막는다(self):
        self.gate("start", "--kind", "chore", "--title", "t", "--with", "quick")
        self.assertNotIn("block", self.hook("stop"))
        self.bash("python -X utf8 .gate/gate.py status", "record", tool_response="P001 t: RECORD (chore)\r\n")
        stay = "P001 t가 RECORD에 머물러 있다"
        self.assertIn(stay, self.hook("stop"))
        self.assertNotIn(stay, self.hook("stop", turn="t2"))
        self.write("src/a.py", "a = 1\n")
        self.hook("record", turn="t2", tool_name="apply_patch",
                  tool_input={"command": "*** Begin Patch\n*** Add File: src/a.py\n+a = 1\n*** End Patch"})
        self.assertIn("커밋하지 않은 변경이 있다", self.hook("stop", turn="t2"))
        self.hook("agent-start", turn="s1", agent_id="a1")
        self.assertIn("서브에이전트가 아직 돌고 있다", self.hook("stop", turn="t2"))
        self.hook("agent-stop", turn="s1", agent_id="a1")
        self.assertIn("커밋하지 않은 변경이 있다", self.hook("stop", turn="t2"))

    def test_세션을_시작하면_할_일을_넣고_서브에이전트에는_넣지_않는다(self):
        self.gate("start", "--kind", "chore", "--title", "t")
        self.assertIn("P001 t: IMPLEMENT", self.hook("session", source="startup"))
        self.assertIn("진행 중인 계획", self.hook("prompt", prompt="x"))
        self.assertEqual(self.hook("prompt", prompt="x", agent_id="a1"), "")

    def test_Codex를_모르는_예전_엔진에서는_hook이_아무것도_하지_않는다(self):
        self.edit(".gate/gatekit/hooks.py", ("CODEX = False", "OLD = False"))
        self.assertEqual(self.patch("*** Add File: src/a.py", "+a"), "")

    def reviewer(self, **env):
        self.fake_cli("codex", FAKE_CODEX)
        self.env |= {"CODEX_HOME": str(self.root / "no-home")} | env
        self.gate("start", "--kind", "feature", "--title", "f")
        self.edit("plans/P001.md", ("## 요구사항\n", "## 요구사항\n\nok를 둔다.\n"),
                  ("| 기준 | 확인 방법 |\n|---|---|", "| 기준 | 확인 방법 |\n|---|---|\n| ok | 테스트 |"),
                  ("## 범위 밖\n", "## 범위 밖\n\n없음\n"))

    def test_Codex_세션에서는_codex를_읽기_전용으로_불러_검토받는다(self):
        self.reviewer(CODEX_THREAD_ID="x")
        self.assertIn("검토자 호출 1회(codex 기본 모델", self.gate("next", "P001").stdout)
        r = self.gate("next", "P001", "--review")
        self.assertIn("P001 f: PLAN", r.stdout, r.stdout + r.stderr)
        call = self.calls()[-1]
        self.assertEqual(call["args"][0], "exec")
        self.assertEqual(call["args"][call["args"].index("-s") + 1], "read-only")
        self.assertIn("--ignore-user-config", call["args"])
        self.assertIn("model_reasoning_effort=high", call["args"])
        self.assertNotIn("sonnet", call["args"])
        rev = json.loads((self.root / ".gate" / "state.json").read_text(encoding="utf-8"))["plans"]["P001"]["review"]["SPEC"]
        self.assertEqual((rev["session"], rev["model"]), ("t1", "codex 기본/high"))

    def test_codex_검토자가_파일을_읽지_않고_답하면_통과로_치지_않는다(self):
        self.reviewer(CODEX_THREAD_ID="x")
        Path(str(self.log) + ".result").write_text(json.dumps({"pass": True, "missing": [], "read": False}), encoding="utf-8")
        r = self.gate("next", "P001", "--review")
        self.assertEqual(r.returncode, 1)
        self.assertIn("파일을 읽지 못했거나 읽지 않고 답했다", r.stdout)

    def test_review_cli로_검토자를_고정하고_모르는_값은_lint가_알린다(self):
        self.edit(".gate/config.toml", ("[review]\n", '[review]\ncli = "codex"\ncodex_model = "m1"\n'))
        self.reviewer()
        self.assertIn("P001 f: PLAN", self.gate("next", "P001", "--review").stdout)
        self.assertIn("m1", self.calls()[-1]["args"])
        self.edit(".gate/config.toml", ('cli = "codex"', 'cli = "other"'))
        self.assertIn("[review] cli는 claude, codex 중 하나다", self.gate("lint").stdout)


class ConnectTest(Repo):
    """설치된 도구를 찾아 플러그인을 연결하는 스크립트"""
    FAKE = '''import json, os, sys
from pathlib import Path
cli, args = os.environ["GATE_FAKE_CLI_" + Path(sys.argv[0]).stem.upper()], sys.argv[1:]
with open(os.environ["GATE_FAKE_LOG"], "a", encoding="utf-8") as f:
    f.write(json.dumps([cli, *args]) + "\\n")
'''

    def test_깔린_도구만_보고_연결되지_않은_도구에_설치한다(self):
        name = "dynamic-stagegate-harness"
        version = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"]
        for cli in ("claude", "codex"):
            self.fake_cli(cli, self.FAKE)
            self.env[f"GATE_FAKE_CLI_{cli.upper()}"] = cli
        self.env |= {"CLAUDE_CONFIG_DIR": str(self.root / "c"), "CODEX_HOME": str(self.root / "x")}
        self.write("c/plugins/known_marketplaces.json", json.dumps({name: {}}))
        self.write("c/plugins/installed_plugins.json", json.dumps({"plugins": {f"{name}@{name}": [{"version": version}]}}))

        def connect(*args):
            r = run([*PY, str(PLUGIN / "scripts" / "connect.py"), *args], self.root, env=self.env)
            self.assertEqual(r.returncode, 0, r.stderr)
            return r.stdout
        out = connect()
        self.assertIn(f"Claude Code: 연결됨({version})", out)
        self.assertIn("Codex: 연결 안 됨", out)
        self.assertFalse(self.log.exists())
        self.assertIn("/hooks에서", connect("--install", "--source", "D"))
        self.assertEqual(self.calls(), [["codex", "plugin", "marketplace", "add", "D"], ["codex", "plugin", "add", f"{name}@{name}"]])
        self.write("x/config.toml", f'[marketplaces.{name}]\nsource = "D"\n[plugins."{name}@{name}"]\nenabled = true\n')
        (self.root / "x" / "plugins" / "cache" / name / name / "0.1.0").mkdir(parents=True)
        self.assertIn("Codex: 버전이 낮음(0.1.0", connect())
        connect("--install")
        self.assertEqual(self.calls()[-2], ["codex", "plugin", "marketplace", "upgrade", name])

    def test_두_도구의_플러그인_버전과_hook_이벤트가_맞는다(self):
        a, b = (json.loads((PLUGIN / d / "plugin.json").read_text(encoding="utf-8")) for d in (".claude-plugin", ".codex-plugin"))
        self.assertEqual((a["name"], a["version"], a["description"]), (b["name"], b["version"], b["description"]))
        claude, codex = (json.loads((PLUGIN / "hooks" / f).read_text(encoding="utf-8"))["hooks"] for f in ("hooks.json", "codex.json"))
        self.assertEqual(set(codex) - set(claude), {"SubagentStart", "SubagentStop"})
        self.assertEqual(set(claude) - set(codex), set())
        for groups in codex.values():  # Codex는 args를 읽지 않아 명령 한 줄에 다 적어야 한다
            for h in (h for g in groups for h in g["hooks"]):
                self.assertNotIn("args", h)
                self.assertRegex(h["command"], r"run\.py\" [a-z-]+ codex$")


if __name__ == "__main__":
    unittest.main()
