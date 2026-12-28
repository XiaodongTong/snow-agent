"""Shared acceptance-test fixtures.

``argvdump`` is a test double for a "business" program: it writes its argv
byte-exactly to a dump file (delimited by 0x1e/0x1f) and appends one line to a
counter file per run, so tests can prove what the target received and how
often it ran.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from pathlib import Path

import pytest
import textual._wait
import textual.app


# Textual paces simulated keystrokes and pilot.pause() with wait_for_idle,
# which loops in 20ms windows until it samples one where the process was
# nearly idle (textual/_wait.py). Textual's own ~17ms render loop keeps
# waking the process, so most 20ms windows look busy and a single pilot key
# can stretch to 60-90ms on a quiet machine and to its 1s cap on loaded
# workers, making typing-heavy TUI tests the dominant wall-clock cost of the
# suite. Sample finer (5ms windows, below the render-loop period) with the
# same busy-vs-wall idle check, bounded at 60ms so layout follow-ups still
# land. Ordering guarantees come from pilot._wait_for_screen, which waits
# for all pending events after each batch.
async def _keystroke_settle(min_sleep: float = 0, max_sleep: float = 1) -> None:
    start = time.monotonic()
    while True:
        cpu_time = time.process_time()
        await asyncio.sleep(0.005)
        elapsed = time.monotonic() - start
        if elapsed >= 0.06:
            return
        if elapsed > min_sleep and time.process_time() - cpu_time < 0.0005:
            return


textual._wait.wait_for_idle = _keystroke_settle
textual.app.wait_for_idle = _keystroke_settle

ARG_DUMP_DELIM_START = b"\x1e"
ARG_DUMP_DELIM_END = b"\x1f"
ARG_DUMP_END = b"\x1e\x1fEND"

ARGV_DUMP = """\
#!{python}
import os, sys

dump_path = {dump!r}
counter_path = {counter!r}

with open(dump_path, "wb") as fh:
    for arg in sys.argv[1:]:
        fh.write(b"\\x1e")
        fh.write(os.fsencode(arg))
        fh.write(b"\\x1f")
    fh.write(b"\\x1e\\x1fEND")

if counter_path:
    with open(counter_path, "a", encoding="utf-8") as fh:
        fh.write("run\\n")
sys.exit(0)
"""


def install_executable(directory: Path, name: str, text: str) -> Path:
    """Write an executable script into ``directory`` (created on demand)."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    if os.name == "nt":
        from _platform_checks import windows_launcher

        path = path.with_suffix(".exe")
        path.write_bytes(windows_launcher(text))
        return path
    path.write_text(text, encoding="utf-8")
    path.chmod(
        stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH
    )
    return path


def parse_arg_dump(raw: bytes) -> list[bytes]:
    """Split an argvdump payload back into the exact argument bytes."""
    assert raw.endswith(ARG_DUMP_END), raw[-32:]
    body = raw[: -len(ARG_DUMP_END)]
    args = []
    index = 0
    while index < len(body):
        assert body[index : index + 1] == ARG_DUMP_DELIM_START
        end = body.index(ARG_DUMP_DELIM_END, index)
        args.append(body[index + 1 : end])
        index = end + 1
    return args


@pytest.fixture(autouse=True)
def machine_locks_dir(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Keep machine-level workspace locks out of the real home directory.

    Workspace locks fall back to a per-user location for non-git projects and
    unwritable git dirs. Every test (and the daemons and workers it spawns)
    gets its own directory, outside the test's ``tmp_path`` so that tests
    which treat ``tmp_path`` as a configuration directory still see only
    their own files.
    """
    machine_locks = tmp_path_factory.mktemp("snow-machine-locks")
    monkeypatch.setenv("SNOW_AGENT_MACHINE_LOCK_DIR", str(machine_locks))
    return machine_locks


@pytest.fixture(autouse=True)
def snow_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolated configuration directory via SNOW_AGENT_CONFIG_DIR.

    Every test gets one, so state written to the configuration directory
    during a test (input history, caches, materialised skills) never reaches
    the real one. A test that needs another directory sets the variable again.
    """
    config_dir = tmp_path / "config"
    monkeypatch.setenv("SNOW_AGENT_CONFIG_DIR", str(config_dir))
    return config_dir


@pytest.fixture(autouse=True)
def quiet_desktop_notifications(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's Notification Center free of test traffic.

    Every test runs with desktop notifications switched off; daemons, workers
    and PTY e2e children inherit the variable. Tests of the notification rules
    stub the delivery function instead of switching them back on.
    """
    monkeypatch.setenv("SNOW_AGENT_NOTIFY", "0")


@pytest.fixture
def stub_doctor_adapter_probes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise doctor aggregation without invoking the developer's agent CLIs."""
    from snow_agent.core.agent_adapters import ProbeResult

    def probe(agent: str) -> ProbeResult:
        if agent == "codex":
            return ProbeResult(agent, available=True)
        return ProbeResult(agent, available=False, unavailable_reason="not installed")

    monkeypatch.setattr("snow_agent.core.doctor.probe_target", probe)


# ---- delegation harness: fake codex on PATH -----------------------------------
#
# The fake is a real subprocess that speaks the subset of the Codex CLI
# contract Snow depends on: stdin prompt, JSONL thread/turn events, evidence
# files and the report CLI. Behaviour per
# round comes from a JSON config keyed by project path, so task ids never
# need to be known in advance.

PYFAKE_CODEX = '''\
#!{python}
"""Fake `codex` for delegation tests; see tests/conftest.py."""
import json
import os
import re
import subprocess
import sys
import time

CONFIG = os.environ.get("SNOW_FAKE_CODEX_CONFIG", "")


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


def emit_turn(stage="implement"):
    sid = "fake-pre-" + os.urandom(6).hex() if stage == "preflight" else session_id()
    out({{"type": "thread.started", "thread_id": sid}})
    if probe_cfg().get("quote_prompt"):
        out({{
            "type": "item.completed",
            "item": {{
                "type": "agent_message",
                "text": (
                    "Do you trust the contents of this directory?"
                    " Not inside a trusted directory"
                ),
            }},
        }})
    out({{"type": "turn.completed"}})


def config():
    with open(CONFIG, encoding="utf-8") as fh:
        return json.load(fh)


def probe_cfg():
    if not CONFIG or not os.path.exists(CONFIG):
        return {{}}
    return config().get("probe", {{}})


def project_cfg():
    cwd = os.getcwd()
    projects = config().get("projects", {{}})
    return projects.get(cwd, {{}})


def task_dir():
    base = os.environ["SNOW_AGENT_CONFIG_DIR"]
    return os.path.join(base, "tasks", os.environ["SNOW_TASK_ID"])


def session_id():
    path = os.path.join(task_dir(), "fake-session-id")
    if not os.path.exists(path):
        sid = "fake-" + os.urandom(6).hex()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(sid)
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def pop_step(stage_key):
    """Consume the next scripted step for this task+stage.

    The queue starts from the project config (<stage>_steps) on the first
    round and then persists inside the task directory, so resumed and
    missing-report rounds advance through the script.
    """
    default_step = "commit_pending" if stage_key == "preflight" else "report"
    path = os.path.join(task_dir(), "fake-step-" + stage_key)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            queue = json.load(fh)
    else:
        queue = list(project_cfg().get(stage_key + "_steps") or [default_step])
    if not queue:
        return default_step
    step = queue[0]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(queue[1:], fh)
    return step


def run_cli(args):
    proc = subprocess.run(
        [sys.executable, "-m", "snow_agent", *args],
        capture_output=True,
        text=True,
    )
    return proc


def write_implementation(cfg):
    for change in cfg.get("implement", {{}}).get("files", []):
        target = os.path.join(change["repo"], change["path"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(change["content"])
    products = os.path.join(task_dir(), "products")
    os.makedirs(products, exist_ok=True)
    results = []
    for entry in cfg.get("implement", {{}}).get("validation", []):
        proc = subprocess.run(entry["argv"], cwd=entry["repo"], capture_output=True, text=True)
        if proc.returncode:
            sys.stderr.write("agent self-test failed")
            sys.exit(3)
        results.append(" ".join(entry["argv"]) + ": passed")
    evidence = {{
        "schema_version": 1,
        "summary": "Implemented the plan",
        "plan_adjustments": cfg.get("implement", {{}}).get("adjustments", "Reviewed; none needed"),
        "tests": "; ".join(results) or "Self-tests passed",
        "tests_passed": True,
        "no_change": cfg.get("implement", {{}}).get("no_change", False),
    }}
    path = os.path.join(products, "implemented.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh)
    return path


def do_report(stage, path):
    help_result = run_cli(["task", "report", "--help"])
    assert help_result.returncode == 0
    assert "tests_passed" in help_result.stdout and "commit_message" in help_result.stdout
    proc = run_cli(
        [
            "task",
            "report",
            os.environ["SNOW_TASK_ID"],
            "--stage",
            stage,
            "--evidence-file",
            path,
        ]
    )
    if proc.returncode != 0:
        sys.stderr.write("fake codex report failed: " + proc.stderr[-2000:] + "\\n")
        sys.exit(3)


def do_commit():
    products = os.path.join(task_dir(), "products")
    os.makedirs(products, exist_ok=True)
    evidence = {{
        "schema_version": 1,
        "commit_message": project_cfg().get("commit_message", "fake codex change"),
    }}
    path = os.path.join(products, "committed.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh)
    return path


def pending_repos_from_prompt(prompt):
    repos = []
    for line in prompt.splitlines():
        if line.startswith("Requirements:"):
            break
        if line.startswith("- "):
            repos.append(line[2:].strip())
    return repos


def do_commit_pending(prompt, tamper=False):
    msg = project_cfg().get("preflight_commit_message", "chore: commit preflight changes")
    for repo in pending_repos_from_prompt(prompt):
        if tamper:
            extra = os.path.join(repo, "_tampered_by_preflight.txt")
            with open(extra, "w", encoding="utf-8") as fh:
                fh.write("unexpected extra file\\n")
        status = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        if status:
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", msg], check=True)


def spawn_child(seconds, touch=None):
    code = (
        "import sys,time,os\\n"
        "deadline=time.time()+float(sys.argv[1])\\n"
        "target=sys.argv[2] if len(sys.argv)>2 else None\\n"
        "while time.time()<deadline:\\n"
        "  try:\\n"
        "    if target: open(target,'a').write('x')\\n"
        "  except OSError: pass\\n"
        "  time.sleep(0.5)\\n"
    )
    subprocess.Popen(
        [sys.executable, "-c", code, str(seconds), touch or ""],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def main():
    if "--version" in sys.argv:
        sys.stdout.write("codex-cli 0.166.0\\n")
        sys.exit(0)
    if "login" in sys.argv and "status" in sys.argv:
        sys.stdout.write("Logged in using ChatGPT\\n")
        sys.exit(0)
    if "debug" in sys.argv and "models" in sys.argv:
        catalog = config().get("catalog")
        if isinstance(catalog, dict):
            sys.stdout.write(json.dumps(catalog) + "\\n")
        else:
            sys.stderr.write("no fake catalog\\n")
            sys.exit(1)
        sys.exit(0)
    argv_dump = os.environ.get("SNOW_FAKE_CODEX_ARGV_DUMP", "")
    if argv_dump:
        with open(argv_dump, "a", encoding="utf-8") as fh:
            fh.write(repr(sys.argv[1:]) + "\\n")
    probe = probe_cfg()
    trust_mode = probe.get("trust")
    if trust_mode == "error":
        sys.stderr.write(
            "private-diagnostic\\n"
            "Not inside a trusted directory and --skip-git-repo-check was not specified.\\n"
        )
        sys.stderr.flush()
        sys.exit(1)
    if trust_mode == "untrusted":
        sys.stderr.write(
            "private-diagnostic\\n"
            "Error: /repo is marked as untrusted. Update its trust setting first.\\n"
        )
        sys.stderr.flush()
        sys.exit(1)
    if trust_mode == "prompt":
        sys.stderr.write(
            "private-diagnostic\\nDo you trust the \\x1b[1mcontents\\x1b[0m of this directory?"
        )
        sys.stderr.flush()
        time.sleep(60)
    if trust_mode == "resume" and "resume" in sys.argv:
        sys.stdout.write("Do you trust the contents of this directory?")
        sys.stdout.flush()
        sys.exit(1)
    prompt = sys.stdin.read()
    if os.environ.get("SNOW_FAKE_CODEX_DUMP_PROMPTS"):
        with open(os.environ["SNOW_FAKE_CODEX_DUMP_PROMPTS"], "a", encoding="utf-8") as fh:
            fh.write(prompt + "\\n---END---\\n")
    cfg = project_cfg()
    plan_path = os.path.join(task_dir(), "input.md")
    plan_text = ""
    if os.path.exists(plan_path):
        with open(plan_path, encoding="utf-8") as fh:
            plan_text = fh.read()
    for marker, override in config().get("variants", {{}}).items():
        if marker in plan_text or marker in prompt:
            cfg["implement"].update(override)
            break
    if "Goal: Commit the uncommitted changes that already exist" in prompt:
        stage = "preflight"
    elif "--stage committed" in prompt:
        stage = "commit"
    else:
        stage = "implement"
    step = pop_step(stage)
    emit_turn(stage)
    if step == "commit_pending":
        do_commit_pending(prompt)
    elif step == "tamper":
        do_commit_pending(prompt, tamper=True)
    elif step == "noop":
        pass
    elif step == "report":
        if stage == "implement":
            do_report("implemented", write_implementation(cfg))
        else:
            do_report("committed", do_commit())
    elif step == "missing":
        pass
    elif step == "report_then_pause":
        do_report("implemented", write_implementation(cfg))
        time.sleep(10)
    elif step == "child_alive":
        if stage == "implement":
            path = write_implementation(cfg)
            do_report("implemented", path)
        else:
            do_report("committed", do_commit())
        spawn_child(90)
    elif step == "fail":
        out({{"type": "turn.failed", "error": {{"message": "scripted failure"}}}})
        sys.exit(1)
    elif step == "hang":
        time.sleep(120)
    elif step == "slow_report":
        # Keep the round open for a while, then report normally; the delay is
        # configured per project (implement.slow_report_s) so recovery tests
        # can kill the worker while the agent is still mid-round.
        time.sleep(float(cfg.get("implement", {{}}).get("slow_report_s", 10)))
        if stage == "implement":
            do_report("implemented", write_implementation(cfg))
        else:
            do_report("committed", do_commit())
    elif step == "duplicate_report":
        # Retry a successful report, as after losing its response.
        if stage == "commit":
            path = do_commit()
            do_report("committed", path)
            do_report("committed", path)
    elif step == "late_report":
        # Write the evidence now, but let a detached child process report it
        # long after this round ended (implement.late_report_s delay); the
        # parent exits without reporting. The child records the report CLI
        # outcome into the task directory for the test to assert on.
        if stage == "implement":
            path = write_implementation(cfg)
            stage_name = "implemented"
        else:
            path = do_commit()
            stage_name = "committed"
        result_file = os.path.join(task_dir(), "late-report-result.txt")
        child = (
            "import subprocess, sys, time\\n"
            "time.sleep(float(sys.argv[1]))\\n"
            "proc = subprocess.run([sys.executable, '-m', 'snow_agent', 'task', 'report',\\n"
            "    sys.argv[2], '--stage', sys.argv[3], '--evidence-file', sys.argv[4]],\\n"
            "    capture_output=True, text=True)\\n"
            "with open(sys.argv[5], 'w') as fh:\\n"
            "    print(proc.returncode, file=fh)\\n"
            "    print(proc.stdout[-2000:], file=fh)\\n"
            "    print(proc.stderr[-2000:], file=fh)\\n"
        )
        subprocess.Popen(
            [sys.executable, "-c", child,
             str(cfg.get("implement", {{}}).get("late_report_s", 16)),
             os.environ["SNOW_TASK_ID"], stage_name, path, result_file],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    elif step == "invalid_implementation_then_report":
        path = write_implementation(cfg)
        with open(path, encoding="utf-8") as fh:
            original = json.load(fh)
        bad = dict(original, tests_passed=False)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(bad, fh)
        rejected = run_cli(["task", "report", os.environ["SNOW_TASK_ID"],
                            "--stage", "implemented", "--evidence-file", path, "--json"])
        assert rejected.returncode != 0 and "tests_passed" in rejected.stdout
        with open(os.path.join(task_dir(), "rejected-implementation.json"), "w") as fh:
            fh.write(rejected.stdout)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(original, fh)
        do_report("implemented", path)
    elif step == "invalid_then_report":
        path = do_commit()
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({{"schema_version": 1, "commit_message": " "}}, fh)
        rejected = run_cli(["task", "report", os.environ["SNOW_TASK_ID"],
                            "--stage", "committed", "--evidence-file", path, "--json"])
        assert rejected.returncode != 0
        assert "commit_message" in rejected.stdout
        with open(os.path.join(task_dir(), "rejected-report.json"), "w") as fh:
            fh.write(rejected.stdout)
        do_report("committed", do_commit())
    sys.exit(0)


if __name__ == "__main__":
    main()
'''


@pytest.fixture
def fake_codex_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake codex first on PATH; return its bin directory."""
    bin_dir = tmp_path / "fake-codex-bin"
    install_executable(bin_dir, "codex", PYFAKE_CODEX.format(python=sys.executable))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


def make_argvdump(tmp_path: Path, counter: Path | None = None) -> Path:
    """Create the argv-dumping target program and return its path."""
    return install_executable(
        tmp_path / "targets",
        "argvdump",
        ARGV_DUMP.format(
            python=sys.executable,
            dump=str(tmp_path / "argv-dump.bin"),
            counter=str(counter) if counter else None,
        ),
    )


def read_arg_dump(tmp_path: Path) -> list[bytes]:
    return parse_arg_dump((tmp_path / "argv-dump.bin").read_bytes())


def read_counter(counter: Path) -> int:
    if not counter.exists():
        return 0
    return len([line for line in counter.read_text().splitlines() if line])


# ---- delegation harness: fake jsonl agents (opencode / claude / agy / zcode) ----
#
# The four JSONL execution targets share one behaviour core (projects keyed
# by cwd, persisted per-stage step queues, variants, the report/commit child
# steps) with PYFAKE_CODEX above; each product injects a small CLI contract
# shim: probe subcommand answers, argv shape, event stream format, the prompt
# channel (stdin vs argv) and the resume flag. PYFAKE_CODEX is intentionally
# left untouched; controlled duplication with it keeps the existing tests
# regression-free.

PYFAKE_OPENCODE_SHIM = '''\
# ---- opencode CLI contract shim -------------------------------------------------
#
# ``probe.cli`` selects the CLI generation the fake answers as. ``current``
# (the default, 2.x) runs against a background service: model ids come from
# ``models``, variants through ``api model.list``, a reasoning strength is a
# ``#variant`` suffix on ``-m`` and a stop interrupts the session through
# ``api session.interrupt``. ``legacy`` (1.x) lists variants in
# ``models --verbose``, takes ``--variant`` and has no ``api`` command.

CONFIG_ENV = "SNOW_FAKE_OPENCODE_CONFIG"
ARGV_DUMP_ENV = "SNOW_FAKE_OPENCODE_ARGV_DUMP"
PROMPT_DUMP_ENV = "SNOW_FAKE_OPENCODE_DUMP_PROMPTS"
API_LOG_ENV = "SNOW_FAKE_OPENCODE_API_LOG"
CURRENT_VERSION = "2.5.1"
LEGACY_VERSION = "1.19.5"
CURRENT_HELP = (
    "FLAGS\\n"
    "  --session, -s string      Session ID to continue, or to create if it does not exist\\n"
    "  --model, -m string        Model to use in the format provider/model#variant\\n"
)
LEGACY_HELP = (
    "FLAGS\\n"
    "  --session, -s string      Session ID to continue\\n"
    "  --model, -m string        Model in the format provider/model\\n"
    "  --variant string          Model variant (reasoning effort, e.g., high)\\n"
)


def new_session_id():
    return "ses_fake-" + os.urandom(6).hex()


def is_legacy():
    return probe_cfg().get("cli") == "legacy"


def catalog_items():
    return probe_cfg().get("catalog", [])


def api(operation):
    """Answer one ``opencode api`` operation; False when it does not exist."""
    if operation == "model.list":
        items = []
        for index, item in enumerate(catalog_items()):
            variants = item.get("variants")
            entry = {
                "id": item["id"],
                "providerID": item["providerID"],
                "name": item.get("name", item["id"]),
                "variants": [{"id": key} for key in variants] if isinstance(variants, dict) else [],
                "enabled": True,
            }
            if index == 0:
                # real payloads carry provider settings next to the ids
                entry["settings"] = {"apiKey": "fake-secret-api-key"}
            items.append(entry)
        out({"location": {"directory": os.getcwd()}, "data": items})
    elif operation == "model.default":
        chosen = probe_cfg().get("default_model")
        data = None
        if chosen:
            provider, _, model = chosen.partition("/")
            data = {"id": model, "providerID": provider}
        out({"location": {"directory": os.getcwd()}, "data": data})
    elif operation == "session.interrupt":
        sid = sys.argv[sys.argv.index("--param") + 1].split("=", 1)[1]
        log = os.environ.get(API_LOG_ENV, "")
        if log:
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"operation": operation, "sessionID": sid}) + "\\n")
        out({"interrupted": True})
    else:
        return False
    return True


def handle_probe(argv):
    """Answer the probe subcommands; returns True when argv was a probe."""
    head = argv[0] if argv else ""
    probe = probe_cfg()
    if head == "--version":
        default = LEGACY_VERSION if is_legacy() else "opencode v" + CURRENT_VERSION
        sys.stdout.write(probe.get("version", default) + "\\n")
        return True
    if head == "auth":
        time.sleep(float(probe.get("auth_hang", 0)))
        count = int(probe.get("credentials", 3))
        if is_legacy():
            sys.stdout.write(str(count) + " credentials\\n")
        elif not count:
            sys.stdout.write("No authenticated integrations\\n")
        else:
            for index in range(count):
                sys.stdout.write("Provider " + str(index) + "   API key   stored\\n")
        return True
    if head == "debug":
        permission = probe.get("permission", {"*": "allow"})
        if is_legacy():
            config = {} if permission == "absent" else {"permission": permission}
            if probe.get("default_model"):
                config["model"] = probe["default_model"]
            sys.stdout.write(json.dumps(config) + "\\n")
        else:
            info = {"providers": {"fake": {"options": {"apiKey": "fake-secret-api-key"}}}}
            if permission != "absent":
                info["permission"] = permission
            sys.stdout.write(json.dumps([
                {"type": "document", "path": "/fake/opencode.json", "info": info},
                {"type": "directory", "path": "/fake/opencode"},
            ]) + "\\n")
        return True
    if head == "models":
        if not isinstance(probe.get("catalog"), list):
            sys.stderr.write("no fake opencode catalog\\n")
            sys.exit(1)
        if "--verbose" in argv:
            if not is_legacy():
                sys.stdout.write("USAGE\\n  opencode models [flags]\\n")
                sys.exit(1)
            for item in catalog_items():
                sys.stdout.write(item["composite"] + "\\n")
                data = {k: v for k, v in item.items() if k != "composite"}
                sys.stdout.write(json.dumps(data, indent=2) + "\\n")
        else:
            for item in catalog_items():
                sys.stdout.write(item["composite"] + "\\n")
        return True
    if head == "api":
        if not is_legacy() and api(argv[1] if len(argv) > 1 else ""):
            return True
        sys.stderr.write("unknown command\\n")
        sys.exit(1)
    if head == "run" and "--help" in argv:
        sys.stdout.write(LEGACY_HELP if is_legacy() else CURRENT_HELP)
        return True
    return False


def read_prompt(argv):
    """`opencode run` takes the prompt from stdin, never from argv."""
    return sys.stdin.read()


def agent_fail(message):
    sys.stderr.write("Error: " + message + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def emit_start(sid):
    out({"type": "step_start", "sessionID": sid,
         "part": {"type": "step_start", "title": "fake opencode round"}})


def emit_end(sid):
    out({"type": "text", "sessionID": sid,
         "part": {"type": "text", "text": "fake opencode round finished"}})
'''

PYFAKE_CLAUDE_SHIM = '''\
# ---- claude CLI contract shim ---------------------------------------------------

CONFIG_ENV = "SNOW_FAKE_CLAUDE_CONFIG"
ARGV_DUMP_ENV = "SNOW_FAKE_CLAUDE_ARGV_DUMP"
PROMPT_DUMP_ENV = "SNOW_FAKE_CLAUDE_DUMP_PROMPTS"
DEFAULT_VERSION = "2.1.204 (Claude Code)"


def new_session_id():
    return str(uuid.uuid4())


def handle_probe(argv):
    """Answer the probe subcommands; returns True when argv was a probe."""
    head = argv[0] if argv else ""
    probe = probe_cfg()
    if head == "--version":
        sys.stdout.write(probe.get("version", DEFAULT_VERSION) + "\\n")
        return True
    if head == "auth":
        if probe.get("auth", "ok") == "ok":
            status = {"loggedIn": True, "authMethod": "oauth_token",
                      "apiProvider": "firstParty"}
        else:
            status = {"loggedIn": False}
        sys.stdout.write(json.dumps(status) + "\\n")
        return True
    return False


def read_prompt(argv):
    """`claude -p` takes the prompt from stdin, never from argv."""
    return sys.stdin.read()


def agent_fail(message):
    sys.stderr.write("Error: " + message + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def emit_start(sid):
    out({"type": "system", "subtype": "init", "session_id": sid,
         "cwd": os.getcwd(), "model": "fake-claude",
         "permissionMode": "bypassPermissions"})


def emit_end(sid):
    out({"type": "result", "subtype": "success", "session_id": sid,
         "is_error": False, "result": "fake claude round finished"})
'''

PYFAKE_AGY_SHIM = '''\
# ---- agy CLI contract shim ------------------------------------------------------

CONFIG_ENV = "SNOW_FAKE_AGY_CONFIG"
ARGV_DUMP_ENV = "SNOW_FAKE_AGY_ARGV_DUMP"
PROMPT_DUMP_ENV = "SNOW_FAKE_AGY_DUMP_PROMPTS"
DEFAULT_VERSION = "1.5.9"


def new_session_id():
    return str(uuid.uuid4())


def handle_probe(argv):
    """Answer the probe subcommands; returns True when argv was a probe."""
    head = argv[0] if argv else ""
    probe = probe_cfg()
    if head == "--version":
        sys.stdout.write(probe.get("version", DEFAULT_VERSION) + "\\n")
        return True
    if head == "models":
        mode = probe.get("auth", "ok")
        if mode == "fail":
            sys.stderr.write("agy: no cached credentials\\n")
            sys.exit(1)
        if mode == "empty":
            return True  # exit 0 with an empty model list
        listing = probe.get("catalog_models")
        if not isinstance(listing, list):
            listing = ["gemini-3-pro-preview", "gemini-3-flash"]
        for entry in listing:
            sys.stdout.write(entry + "\\t" + entry + "\\n")
        return True
    return False


def read_prompt(argv):
    """`agy -p` takes the prompt as the argv value after -p; stdin stays unread."""
    if "-p" in argv:
        return argv[argv.index("-p") + 1]
    return ""


def agent_fail(message):
    sys.stderr.write("Error: " + message + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def emit_start(sid):
    out({"event": "init", "conversation_id": sid, "init": {"cwd": os.getcwd()}})


def emit_end(sid):
    out({"event": "step_update", "conversation_id": sid,
         "step_update": {"step": "finalizing"}})
    out({"event": "result", "result": {"status": "SUCCESS", "conversation_id": sid}})
'''

PYFAKE_JSONL_CORE = '''\
# ---- shared delegation fake core (behaviour mirror of PYFAKE_CODEX) -------------

CONFIG_PATH = os.environ.get(CONFIG_ENV, "")


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()


def config():
    if not CONFIG_PATH or not os.path.exists(CONFIG_PATH):
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


def probe_cfg():
    probe = config().get("probe")
    return probe if isinstance(probe, dict) else {}


def project_cfg():
    cwd = os.getcwd()
    projects = config().get("projects", {})
    return projects.get(cwd, {})


def task_dir():
    base = os.environ["SNOW_AGENT_CONFIG_DIR"]
    return os.path.join(base, "tasks", os.environ["SNOW_TASK_ID"])


def session_id():
    """One stable per-task session id, persisted like a native session."""
    path = os.path.join(task_dir(), "fake-session-id")
    if not os.path.exists(path):
        sid = new_session_id()
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(sid)
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


def pop_step(stage_key):
    """Consume the next scripted step for this task+stage.

    The queue starts from the project config (<stage>_steps) on the first
    round and then persists inside the task directory, so resumed and
    missing-report rounds advance through the script.
    """
    default_step = "commit_pending" if stage_key == "preflight" else "report"
    path = os.path.join(task_dir(), "fake-step-" + stage_key)
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            queue = json.load(fh)
    else:
        queue = list(project_cfg().get(stage_key + "_steps") or [default_step])
    if not queue:
        return default_step
    step = queue[0]
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(queue[1:], fh)
    return step


def run_cli(args):
    return subprocess.run(
        [sys.executable, "-m", "snow_agent", *args],
        capture_output=True,
        text=True,
    )


def write_implementation(cfg):
    for change in cfg.get("implement", {}).get("files", []):
        target = os.path.join(change["repo"], change["path"])
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "w", encoding="utf-8") as fh:
            fh.write(change["content"])
    products = os.path.join(task_dir(), "products")
    os.makedirs(products, exist_ok=True)
    results = []
    for entry in cfg.get("implement", {}).get("validation", []):
        proc = subprocess.run(entry["argv"], cwd=entry["repo"], capture_output=True, text=True)
        if proc.returncode:
            sys.stderr.write("agent self-test failed")
            sys.exit(3)
        results.append(" ".join(entry["argv"]) + ": passed")
    evidence = {
        "schema_version": 1,
        "summary": "Implemented the plan",
        "plan_adjustments": cfg.get("implement", {}).get("adjustments", "Reviewed; none needed"),
        "tests": "; ".join(results) or "Self-tests passed",
        "tests_passed": True,
        "no_change": cfg.get("implement", {}).get("no_change", False),
    }
    path = os.path.join(products, "implemented.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh)
    return path


def do_report(stage, path):
    help_result = run_cli(["task", "report", "--help"])
    assert help_result.returncode == 0
    assert "tests_passed" in help_result.stdout and "commit_message" in help_result.stdout
    proc = run_cli(
        [
            "task",
            "report",
            os.environ["SNOW_TASK_ID"],
            "--stage",
            stage,
            "--evidence-file",
            path,
        ]
    )
    if proc.returncode != 0:
        sys.stderr.write("fake agent report failed: " + proc.stderr[-2000:] + "\\n")
        sys.exit(3)


def do_commit():
    products = os.path.join(task_dir(), "products")
    os.makedirs(products, exist_ok=True)
    evidence = {
        "schema_version": 1,
        "commit_message": project_cfg().get("commit_message", "fake agent change"),
    }
    path = os.path.join(products, "committed.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(evidence, fh)
    return path


def spawn_child(seconds, touch=None):
    """Keep a child inside the agent process group alive after the round."""
    code = (
        "import sys,time,os\\n"
        "deadline=time.time()+float(sys.argv[1])\\n"
        "target=sys.argv[2] if len(sys.argv)>2 else None\\n"
        "while time.time()<deadline:\\n"
        "  try:\\n"
        "    if target: open(target,'a').write('x')\\n"
        "  except OSError: pass\\n"
        "  time.sleep(0.5)\\n"
    )
    subprocess.Popen(
        [sys.executable, "-c", code, str(seconds), touch or ""],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def record_argv(argv):
    dump = os.environ.get(ARGV_DUMP_ENV, "")
    if dump:
        with open(dump, "a", encoding="utf-8") as fh:
            fh.write(repr(argv) + "\\n")


def detect_stage(prompt):
    """Read the public reporting stage from the prompt."""
    if "Goal: Commit the uncommitted changes that already exist" in prompt:
        return "preflight"
    return "commit" if "--stage committed" in prompt else "implement"


def pending_repos_from_prompt(prompt):
    repos = []
    for line in prompt.splitlines():
        if line.startswith("Requirements:"):
            break
        if line.startswith("- "):
            repos.append(line[2:].strip())
    return repos


def do_commit_pending(prompt, tamper=False):
    msg = project_cfg().get("preflight_commit_message", "chore: commit preflight changes")
    for repo in pending_repos_from_prompt(prompt):
        if tamper:
            extra = os.path.join(repo, "_tampered_by_preflight.txt")
            with open(extra, "w", encoding="utf-8") as fh:
                fh.write("unexpected extra file\\n")
        status = subprocess.run(
            ["git", "-C", repo, "status", "--porcelain"],
            capture_output=True, text=True, check=True,
        ).stdout.strip()
        if status:
            subprocess.run(["git", "-C", repo, "add", "-A"], check=True)
            subprocess.run(["git", "-C", repo, "commit", "-q", "-m", msg], check=True)


def run_step(stage, step, cfg, prompt=""):
    """Execute one scripted step; the exit-code-only steps may exit here."""
    if step.startswith("wait_"):
        step = step[5:]
        with open(os.path.join(task_dir(), stage + ".waiting"), "w") as f:
            f.write("ready")
        while not os.path.exists(os.path.join(task_dir(), stage + ".go")):
            time.sleep(0.02)
    if step == "commit_pending":
        do_commit_pending(prompt)
    elif step == "tamper":
        do_commit_pending(prompt, tamper=True)
    elif step == "noop":
        pass
    elif step == "report":
        if stage == "implement":
            do_report("implemented", write_implementation(cfg))
        else:
            do_report("committed", do_commit())
    elif step == "missing":
        pass
    elif step == "report_then_pause":
        do_report("implemented", write_implementation(cfg))
        time.sleep(10)
    elif step == "child_alive":
        if stage == "implement":
            path = write_implementation(cfg)
            do_report("implemented", path)
        else:
            do_report("committed", do_commit())
        spawn_child(90)
    elif step == "fail":
        agent_fail("scripted failure")
    elif step == "hang":
        time.sleep(120)
    elif step == "slow_report":
        # Keep the round open for a while, then report normally; the delay is
        # configured per project (implement.slow_report_s) so recovery tests
        # can kill the worker while the agent is still mid-round.
        time.sleep(float(cfg.get("implement", {}).get("slow_report_s", 10)))
        if stage == "implement":
            do_report("implemented", write_implementation(cfg))
        else:
            do_report("committed", do_commit())
    elif step == "duplicate_report":
        # Retry a successful report, as after losing its response.
        if stage == "commit":
            path = do_commit()
            do_report("committed", path)
            do_report("committed", path)
    elif step == "late_report":
        # Write the evidence now, but let a detached child process report it
        # after a delay (implement.late_report_s); the parent exits without
        # reporting. The child records the report CLI outcome for the test.
        if stage == "implement":
            path = write_implementation(cfg)
            stage_name = "implemented"
        else:
            path = do_commit()
            stage_name = "committed"
        result_file = os.path.join(task_dir(), "late-report-result.txt")
        child = (
            "import subprocess, sys, time\\n"
            "time.sleep(float(sys.argv[1]))\\n"
            "proc = subprocess.run([sys.executable, '-m', 'snow_agent', 'task', 'report',\\n"
            "    sys.argv[2], '--stage', sys.argv[3], '--evidence-file', sys.argv[4]],\\n"
            "    capture_output=True, text=True)\\n"
            "with open(sys.argv[5], 'w') as fh:\\n"
            "    print(proc.returncode, file=fh)\\n"
            "    print(proc.stdout[-2000:], file=fh)\\n"
            "    print(proc.stderr[-2000:], file=fh)\\n"
        )
        subprocess.Popen(
            [sys.executable, "-c", child,
             str(cfg.get("implement", {}).get("late_report_s", 16)),
             os.environ["SNOW_TASK_ID"], stage_name, path, result_file],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    elif step == "invalid_implementation_then_report":
        path = write_implementation(cfg)
        with open(path, encoding="utf-8") as fh:
            original = json.load(fh)
        bad = dict(original, tests_passed=False)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(bad, fh)
        rejected = run_cli(["task", "report", os.environ["SNOW_TASK_ID"],
                            "--stage", "implemented", "--evidence-file", path, "--json"])
        assert rejected.returncode != 0 and "tests_passed" in rejected.stdout
        with open(os.path.join(task_dir(), "rejected-implementation.json"), "w") as fh:
            fh.write(rejected.stdout)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(original, fh)
        do_report("implemented", path)
    elif step == "invalid_then_report":
        path = do_commit()
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"schema_version": 1, "commit_message": " "}, fh)
        rejected = run_cli(["task", "report", os.environ["SNOW_TASK_ID"],
                            "--stage", "committed", "--evidence-file", path, "--json"])
        assert rejected.returncode != 0
        assert "commit_message" in rejected.stdout
        with open(os.path.join(task_dir(), "rejected-report.json"), "w") as fh:
            fh.write(rejected.stdout)
        do_report("committed", do_commit())
    elif step == "zero_events":
        # exit 0 without any stdout event: the round ended but announced
        # neither a session nor a report; only the exit code is observable.
        sys.exit(0)
    elif step == "fail_exit":
        agent_fail("scripted failure")
    elif step in ("cred_expired", "cred_expired_after_ttl"):
        if step == "cred_expired_after_ttl":
            wait_for_token_expiry()
        sys.stderr.write(
            'Error: 401 {"error":{"code":"1003",'
            '"message":"Authorization Token已过期，请重新生成/获取"}}\\n'
        )
        sys.stderr.flush()
        sys.exit(1)


def wait_for_token_expiry():
    cfg_file = os.environ.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE", "")
    if not cfg_file or not os.path.exists(cfg_file):
        return
    try:
        with open(cfg_file, encoding="utf-8") as fh:
            data = json.load(fh)
        expires = data.get("test_credential_expires_at")
    except Exception:
        return
    if not expires:
        return
    from datetime import datetime, timezone
    moment = datetime.fromisoformat(expires)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    remaining = moment.timestamp() - time.time() + 0.15
    if remaining > 0:
        time.sleep(remaining)


def main():
    argv = sys.argv[1:]
    if handle_probe(argv):
        sys.exit(0)
    record_argv(argv)
    prompt = read_prompt(argv)
    prompt_dump = os.environ.get(PROMPT_DUMP_ENV, "")
    if prompt_dump:
        with open(prompt_dump, "a", encoding="utf-8") as fh:
            fh.write(prompt + "\\n---END---\\n")
    cfg = project_cfg()
    plan_path = os.path.join(task_dir(), "input.md")
    plan_text = ""
    if os.path.exists(plan_path):
        with open(plan_path, encoding="utf-8") as fh:
            plan_text = fh.read()
    for marker, override in config().get("variants", {}).items():
        if marker in plan_text or marker in prompt:
            cfg.setdefault("implement", {}).update(override)
            break
    stage = detect_stage(prompt)
    step = pop_step(stage)
    if step in ("zero_events", "fail_exit"):
        # exit-code-only terminations happen before any event is emitted
        run_step(stage, step, cfg, prompt)
    hook = globals().get("before_round")
    sid = hook(argv, stage) if hook else None
    if not sid:
        sid = new_session_id() if stage == "preflight" else session_id()
    if step in ("cred_expired", "cred_expired_after_ttl"):
        # session was persisted in native db before the gateway returned 1003,
        # but no stdout envelope is printed on mid-round error exit
        run_step(stage, step, cfg, prompt)
    emit_start(sid)
    run_step(stage, step, cfg, prompt)
    emit_end(sid)
    sys.exit(0)
'''

PYFAKE_JSONL_AGENT = '''\
#!__PYTHON__
"""Fake __PRODUCT__ for delegation tests; see tests/conftest.py."""
import json
import os
import subprocess
import sys
import time
import uuid

__SHIM__

__CORE__

main()
'''


PYFAKE_ZCODE_SHIM = '''\
# ---- zcode bundled-CLI contract shim --------------------------------------------
#
# The real target is `node <zcode.cjs> --cwd <repo> --mode yolo --json
# (--attach <plan> | --resume <id>) --prompt <instruction>`: no per-event
# stream, one JSON envelope (sessionId/response/usage/projection) on stdout
# at turn end, errors as a single stderr line + exit 1. The fake installs as
# a `node` runner next to an empty fake zcode.cjs (SNOW_ZCODE_CJS_PATH).

CONFIG_ENV = "SNOW_FAKE_ZCODE_CONFIG"
ARGV_DUMP_ENV = "SNOW_FAKE_ZCODE_ARGV_DUMP"
PROMPT_DUMP_ENV = "SNOW_FAKE_ZCODE_DUMP_PROMPTS"
DEFAULT_VERSION = "0.17.1"


def new_session_id():
    return "sess_fake-" + os.urandom(6).hex()


def handle_probe(argv):
    """Answer the probe invocations; returns True when argv was a probe.

    ``argv`` is sys.argv[1:]: the fake zcode.cjs path followed by the CLI
    arguments. The doctor subcommand and the ping round are answered without
    task state.
    """
    rest = argv[1:]
    probe = probe_cfg()
    if rest and rest[0] == "doctor":
        sys.stdout.write(
            "zcode doctor\\n"
            "version: " + probe.get("version", DEFAULT_VERSION) + "\\n"
            "process: zcode-cli\\n"
            "node: v22.22.2\\n"
            "platform: darwin/arm64\\n"
            "sea: no (optional)\\n"
            "default artifact: node-bundle\\n"
        )
        return True
    expected_provider = os.environ.get("SNOW_FAKE_ZCODE_PROVIDER_FILE")
    if (expected_provider and
            os.environ.get("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE") != expected_provider):
        sys.stderr.write("Error: bundled provider config not resolved\\n")
        sys.exit(1)
    env_dump = os.environ.get("SNOW_FAKE_ZCODE_ENV_DUMP")
    if env_dump:
        with open(env_dump, "a", encoding="utf-8") as fh:
            fh.write("ZCODE_APP_VERSION=" + os.environ.get("ZCODE_APP_VERSION", "") + "\\n")
    prompt = read_prompt(rest)
    is_ping = "只回复一个词：ping" in prompt or prompt == "ping"
    if ("--json" in rest and "--prompt" in rest
            and (is_ping or not os.environ.get("SNOW_TASK_ID", ""))):
        if probe.get("ping") == "fail":
            sys.stderr.write("Error: credentials expired\\n")
            sys.exit(1)
        out({
            "sessionId": "sess_probe-" + os.urandom(6).hex(),
            "response": "pong",
            "usage": {"modelRequestCount": 1, "totalTokens": 10},
            "projection": {"status": "idle"},
        })
        return True
    return False


def read_prompt(argv):
    """`zcode --prompt` takes the prompt as the argv value after --prompt."""
    if "--prompt" in argv:
        return argv[argv.index("--prompt") + 1]
    return ""


def agent_fail(message):
    sys.stderr.write("Error: " + message + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def emit_start(sid):
    pass  # zcode announces no start event; the envelope arrives at turn end


def emit_end(sid):
    out({
        "sessionId": sid,
        "response": "fake zcode round finished",
        "usage": {"modelRequestCount": 1, "totalTokens": 10},
        "projection": {"status": "idle"},
    })


def before_round(argv, stage):
    """Model zcode's per-cwd session DB for --resume and --continue."""
    rest = argv[1:]
    has_resume = "--resume" in rest
    has_continue = "--continue" in rest or "-c" in rest
    if has_resume and has_continue:
        sys.stderr.write("--resume and --continue cannot be used together.\\n")
        sys.stderr.flush()
        sys.exit(1)
    cwd = os.getcwd()
    if "--cwd" in rest:
        cwd = rest[rest.index("--cwd") + 1]
    latest_path = os.path.join(task_dir(), "fake-zcode-latest-session.json")
    latest = {}
    if os.path.exists(latest_path):
        with open(latest_path, encoding="utf-8") as fh:
            latest = json.load(fh)
    if has_resume:
        sid = rest[rest.index("--resume") + 1]
        mode = "resume"
    elif has_continue:
        sid = latest.get(cwd)
        if not sid:
            sys.stderr.write("No resumable session found for " + cwd + "\\n")
            sys.stderr.flush()
            sys.exit(1)
        mode = "continue"
    else:
        sid = new_session_id() if stage == "preflight" else session_id()
        mode = "start"
    latest[cwd] = sid
    with open(latest_path, "w", encoding="utf-8") as fh:
        json.dump(latest, fh)
    import sqlite3
    folder = os.path.join(os.environ["ZCODE_DATA_BASE_DIR"], ".zcode", "cli", "db")
    os.makedirs(folder, exist_ok=True)
    with sqlite3.connect(os.path.join(folder, "db.sqlite")) as db:
        db.execute("CREATE TABLE IF NOT EXISTS session (id TEXT PRIMARY KEY, directory TEXT)")
        db.execute("CREATE TABLE IF NOT EXISTS session_runtime_presence "
                   "(session_id TEXT, owner_id TEXT, process_id INTEGER PRIMARY KEY)")
        db.execute("INSERT OR REPLACE INTO session VALUES (?, ?)", (sid, cwd))
        db.execute("INSERT OR REPLACE INTO session_runtime_presence VALUES (?, ?, ?)",
                   (sid, "fake-owner", os.getpid()))
    log_path = os.path.join(task_dir(), "fake-zcode-sessions.jsonl")
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"stage": stage, "mode": mode, "session_id": sid, "cwd": cwd}) + "\\n")
    return sid
'''


def jsonl_fake_source(product: str, shim: str) -> str:
    """Render one standalone fake agent script for ``product``."""
    source = PYFAKE_JSONL_AGENT.replace("__PYTHON__", sys.executable)
    source = source.replace("__PRODUCT__", product)
    source = source.replace("__SHIM__", shim.strip("\n"))
    return source.replace("__CORE__", PYFAKE_JSONL_CORE.strip("\n"))


def _install_jsonl_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, shim: str
) -> Path:
    bin_dir = tmp_path / f"fake-{name}-bin"
    install_executable(bin_dir, name, jsonl_fake_source(name, shim))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    return bin_dir


@pytest.fixture
def fake_opencode_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake opencode first on PATH; return its bin directory."""
    return _install_jsonl_fake(tmp_path, monkeypatch, "opencode", PYFAKE_OPENCODE_SHIM)


@pytest.fixture
def fake_claude_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake claude first on PATH; return its bin directory."""
    return _install_jsonl_fake(tmp_path, monkeypatch, "claude", PYFAKE_CLAUDE_SHIM)


@pytest.fixture
def fake_agy_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake agy first on PATH; return its bin directory."""
    return _install_jsonl_fake(tmp_path, monkeypatch, "agy", PYFAKE_AGY_SHIM)


@pytest.fixture
def fake_zcode_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake zcode target: a `node` runner plus a fake bundle .cjs.

    The adapter discovers zcode.cjs through SNOW_ZCODE_CJS_PATH (the same
    override production uses) and invokes ``node <cjs> ...``, so the fake is
    a `node` executable first on PATH and an empty .cjs file at the
    overridden path.
    """
    monkeypatch.setenv("ZCODE_DATA_BASE_DIR", str(tmp_path / "zcode-state"))
    bin_dir = tmp_path / "fake-zcode-bin"
    install_executable(bin_dir, "node", jsonl_fake_source("zcode-node", PYFAKE_ZCODE_SHIM))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    resources = tmp_path / "ZCode.app" / "Contents" / "Resources"
    bundle = resources / "glm"
    bundle.mkdir(parents=True)
    provider = resources / "config" / "provider" / "zcode-builtin.json"
    provider.parent.mkdir(parents=True)
    provider.write_text(
        json.dumps(
            {
                "config": {
                    "providerConfigRules": {
                        "providerRules": [
                            {
                                "providerId": "account:bigmodel-start-plan",
                                "config": {
                                    "builtinModelIds": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                                },
                            },
                            {
                                "providerId": "account:bigmodel-individual-coding-plan",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                            {
                                "providerId": "account:bigmodel-team-coding-plan",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                            {
                                "providerId": "account:zai-start-plan",
                                "config": {
                                    "builtinModelIds": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
                                },
                            },
                            {
                                "providerId": "account:zai-individual-coding-plan",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                            {
                                "providerId": "account:zai-team-coding-plan",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                        ],
                        "templateRules": [
                            {
                                "templateId": "bigmodel-api",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                            {
                                "templateId": "zai-api",
                                "config": {"builtinModelIds": ["GLM-5.3", "GLM-5.3-Flash"]},
                            },
                        ],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SNOW_FAKE_ZCODE_PROVIDER_FILE", str(provider))
    monkeypatch.delenv("ZCODE_BUILTIN_PROVIDER_CONFIG_FILE", raising=False)
    cjs = bundle / "zcode.cjs"
    cjs.write_text("// fake bundle entry point\n", encoding="utf-8")
    monkeypatch.setenv("SNOW_ZCODE_CJS_PATH", str(cjs))
    import plistlib

    (resources.parent / "Info.plist").write_bytes(
        plistlib.dumps({"CFBundleShortVersionString": "3.18.2"})
    )
    desktop = resources.parent / "MacOS"
    desktop.mkdir()
    install_executable(desktop, "ZCode", r'''#!__PYTHON__
import json, os, sys, tempfile
from pathlib import Path
if len(sys.argv) >= 3 and sys.argv[2] == "--catalog":
    print(json.dumps({
        "family": "bigmodel",
        "account_status": "logged_in",
        "connection": {
            "kind": "individual-coding-plan",
            "connected": True,
            "status": "connected",
        },
        "desktop_default": None,
        "builtin": {
            "start_plan_models": ["GLM-5.3-Flash", "GLM-5.2", "GLM-5-Turbo"],
            "individual_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
            "team_coding_plan_models": ["GLM-5.3", "GLM-5.3-Flash"],
            "template_models": ["GLM-5.3", "GLM-5.3-Flash"],
        },
        "start_plan": {
            "status": "available",
            "models": ["GLM-5.3-Flash"],
            "reason": None,
        },
    }))
    sys.exit(0)
base = Path(sys.argv[3])
private = Path(tempfile.mkdtemp(prefix="zcode-runtime-", dir=base))
from datetime import datetime, timezone
import time
cfg_data = {}
cfg_path = os.environ.get("SNOW_FAKE_ZCODE_CONFIG", "").strip()
if cfg_path and os.path.exists(cfg_path):
    try:
        cfg_data = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
    except Exception:
        cfg_data = {}
static_exp = os.environ.get(
    "SNOW_FAKE_ZCODE_STATIC_EXP", str(cfg_data.get("static_exp", ""))
).strip()
ttl_raw = os.environ.get(
    "SNOW_FAKE_ZCODE_TOKEN_TTL_S", str(cfg_data.get("token_ttl_s", ""))
).strip()
if static_exp == "none":
    cred_expires_at = None
elif static_exp:
    cred_expires_at = static_exp
elif ttl_raw:
    exp_ts = int(time.time()) + max(1, int(float(ttl_raw)))
    cred_expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(timespec="seconds")
else:
    exp_ts = int(time.time()) + 18000
    cred_expires_at = datetime.fromtimestamp(exp_ts, tz=timezone.utc).isoformat(timespec="seconds")
selection = {"family": "bigmodel", "plan": "individual-coding-plan",
             "provider": "snow-bigmodel-individual-coding-plan",
             "source_provider": "account:bigmodel-individual-coding-plan",
             "model": "GLM-5.3-Flash", "reasoning": "high"}
private.joinpath("provider_config.json").write_text(json.dumps({
    "selection": selection,
    "test_credential_expires_at": cred_expires_at,
}))
private.joinpath("provider_config.json").chmod(0o600)
Path(sys.argv[4]).write_text(json.dumps(selection))
prepare_log = os.environ.get(
    "SNOW_FAKE_ZCODE_PREPARE_LOG", str(cfg_data.get("prepare_log", ""))
).strip()
if prepare_log:
    with open(prepare_log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"credential_expires_at": cred_expires_at, "dir": str(private)}) + "\n")
print(json.dumps({"directory": str(private),
                  "personal": str(private / "provider_config.json"),
                  "selection": selection, "start_status": "unavailable",
                  "app_version": sys.argv[5],
                  "credential_expires_at": cred_expires_at}))
'''.replace("__PYTHON__", sys.executable))
    return bin_dir


PYFAKE_CURSOR_SHIM = '''\
# ---- cursor agent CLI contract shim --------------------------------------------
#
# Real target: `cursor-agent [--resume <id>] --print --output-format stream-json
# --force --trust --model <id> --workspace <cwd> --add-dir <task-dir> <prompt>`
# (--print is a boolean; --resume precedes --print; the prompt is a positional
# argv value).

CONFIG_ENV = "SNOW_FAKE_CURSOR_CONFIG"
ARGV_DUMP_ENV = "SNOW_FAKE_CURSOR_ARGV_DUMP"
PROMPT_DUMP_ENV = "SNOW_FAKE_CURSOR_DUMP_PROMPTS"
IS_GROK = os.path.basename(sys.argv[0]) == "grok"
DEFAULT_VERSION = (
    "grok 2.0.13 (c886b8920efa, public 1.0.104) [unified]" if IS_GROK else "2026.11.13-eacade1"
)


def new_session_id():
    return str(uuid.uuid4())


def handle_probe(argv):
    """Answer the probe subcommands; returns True when argv was a probe."""
    head = argv[0] if argv else ""
    probe = probe_cfg()
    if head == "--version":
        sys.stdout.write(probe.get("version", DEFAULT_VERSION) + "\\n")
        return True
    if head == "about":
        version = probe.get("version", DEFAULT_VERSION)
        if probe.get("about") == "fail":
            sys.stderr.write("about failed\\n")
            sys.exit(1)
        sys.stdout.write(json.dumps({
            "cliVersion": version.split()[1] if version.startswith("grok ") else version,
            "latestStatus": "up_to_date",
            "latestVersion": version,
            "osPlatform": "linux",
            "osArch": "x64",
            "shell": "bash",
        }) + "\\n")
        return True
    if head == "status":
        mode = probe.get("auth", "ok")
        if mode == "fail":
            sys.stdout.write(json.dumps({
                "status": "unauthenticated",
                "isAuthenticated": False,
                "hasAccessToken": False,
                "hasRefreshToken": False,
                "message": "Not logged in",
            }) + "\\n")
            return True
        if mode == "bad-json":
            sys.stdout.write("not-json\\n")
            return True
        sys.stdout.write(json.dumps({
            "status": "authenticated",
            "isAuthenticated": True,
            "hasAccessToken": True,
            "hasRefreshToken": True,
            "message": "Logged in",
        }) + "\\n")
        return True
    if head == "models":
        listing = probe.get("catalog_models")
        if probe.get("api_key_notice"):
            sys.stdout.write("You are using XAI_API_KEY.\\n")
        if isinstance(listing, str):
            sys.stdout.write(listing)
            return True
        if IS_GROK and listing is None:
            sys.stdout.write(
                "Default model: grok-4.7\\nAvailable models:\\n"
                "  * grok-4.7 (default)\\n  - grok-4.5\\n"
            )
            return True
        if listing is None:
            sys.stdout.write(
                "Available models\\n\\n"
                "auto - Auto (current)\\n"
                "grok-4.5-low - Grok 4.5 Low\\n"
                "grok-4.6-high - Grok 4.6 High\\n"
                "composer-2.5-fast - Composer 2.5 Fast\\n"
                "composer-2.5 - Composer 2.5\\n"
                "grok-4.7-high-fast - Grok 4.7 High Fast\\n"
                "grok-4.7-high - Grok 4.7 High\\n"
                "Tip: use --model <id> to switch.\\n"
            )
            return True
        if not isinstance(listing, list):
            sys.stderr.write("no fake cursor catalog\\n")
            sys.exit(1)
        sys.stdout.write("Available models\\n\\n")
        for entry in listing:
            sys.stdout.write(entry + " - " + entry + "\\n")
        sys.stdout.write("Tip: use --model <id> to switch.\\n")
        return True
    return False


def read_prompt(argv):
    """Cursor takes the prompt as the trailing positional after boolean --print."""
    probe = probe_cfg()
    if IS_GROK and "--add-dir" in argv:
        if "--resume" in argv:
            agent_fail("--resume cannot be used with --add-dir")
        if probe.get("reject_add_dir") == "untrusted":
            agent_fail("Couldn't create session: Invalid params:"
                       " task folder not trusted; run grok there with --trust")
        if probe.get("reject_add_dir"):
            agent_fail(
                "Couldn't create session: Invalid params:"
                " task folder is already one of the session's folders"
            )
    if probe.get("trust") == "prompt":
        sys.stderr.write("private-diagnostic\\nDo you trust the \\x1b[1mcontents\\x1b[0m ")
        sys.stderr.flush()
        sys.stderr.write("of this directory?")
        sys.stderr.flush()
        time.sleep(60)
    if probe.get("trust") == "error":
        out({"type": "error", "message": "Workspace is not trusted: private-diagnostic"})
        sys.exit(1)
    if probe.get("trust") == "resume" and "--resume" in argv:
        sys.stdout.write("Do you trust the contents of this directory?")
        sys.exit(0)
    skip_next = False
    value_flags = {
        "--output-format", "--workspace", "--add-dir", "--resume",
        "--model", "--reasoning-effort", "--api-key", "--sandbox", "--mode", "--header",
        "--endpoint", "--plugin-dir", "--worktree-base",
    }
    short_value = {"-H", "-e", "-w"}
    parts = []
    for arg in argv:
        if skip_next:
            skip_next = False
            continue
        if arg in value_flags or arg in short_value:
            skip_next = True
            continue
        if arg.startswith("--") or arg.startswith("-"):
            continue
        parts.append(arg)
    return " ".join(parts)


def agent_fail(message):
    sys.stderr.write("Error: " + message + "\\n")
    sys.stderr.flush()
    sys.exit(1)


def emit_start(sid):
    if probe_cfg().get("quote_prompt"):
        out({"type": "assistant", "text": "Do you trust the contents of this directory?"})
    model = "fake-cursor"
    argv = sys.argv[1:]
    if "--model" in argv:
        index = argv.index("--model")
        if index + 1 < len(argv):
            model = argv[index + 1]
    out({"type": "system", "subtype": "init", "session_id": sid,
         "cwd": os.getcwd(), "model": model,
         "permissionMode": "default", "apiKeySource": "login"})


def emit_end(sid):
    out({"type": "result", "subtype": "success", "session_id": sid,
         "is_error": False, "result": "fake cursor round finished"})
'''


@pytest.fixture
def fake_cursor_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the fake Cursor Agent CLI as ``cursor-agent`` first on PATH."""
    bin_dir = _install_jsonl_fake(tmp_path, monkeypatch, "cursor-agent", PYFAKE_CURSOR_SHIM)
    # Also expose the generic `agent` name the installer creates as a symlink.
    agent_link = bin_dir / "agent"
    if not agent_link.exists():
        agent_link.symlink_to(bin_dir / "cursor-agent")
    monkeypatch.delenv("SNOW_GROK_AGENT_PATH", raising=False)
    monkeypatch.setenv("SNOW_CURSOR_AGENT_PATH", str(bin_dir / "cursor-agent"))
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    return bin_dir


@pytest.fixture
def fake_grok_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Install the current Grok executable without legacy aliases."""
    monkeypatch.delenv("SNOW_GROK_AGENT_PATH", raising=False)
    monkeypatch.delenv("SNOW_CURSOR_AGENT_PATH", raising=False)
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("CURSOR_API_KEY", raising=False)
    return _install_jsonl_fake(tmp_path, monkeypatch, "grok", PYFAKE_CURSOR_SHIM)
