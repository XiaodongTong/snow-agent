"""Exit status and deadline of the local and CI pytest entry point."""

import runpy
from pathlib import Path

RUNNER = Path(__file__).resolve().parents[1] / "script" / "run_tests.py"


def test_runner_forwards_selection_and_exit_status(tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pytest.py").write_text(
        "import sys\nprint(sys.argv[1:])\nsys.exit(1)\n", encoding="utf-8"
    )
    run = runpy.run_path(str(RUNNER))["main"]

    assert run(["-m", "", "tests/test_agent_loop.py"]) == 1
    assert "['-m', '', 'tests/test_agent_loop.py']" in capfd.readouterr().out


def test_runner_enforces_deadline_when_pytest_ignores_interrupt(tmp_path, monkeypatch, capfd):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pytest.py").write_text(
        "import signal, time\n"
        "signal.signal(signal.SIGINT, signal.SIG_IGN)\n"
        "print('pytest started', flush=True)\n"
        "time.sleep(10)\n",
        encoding="utf-8",
    )
    run = runpy.run_path(str(RUNNER))["main"]
    monkeypatch.setitem(run.__globals__, "TEST_SECONDS", 2)
    monkeypatch.setitem(run.__globals__, "INTERRUPT_SECONDS", 0.1)

    assert run([]) == 124
    captured = capfd.readouterr()
    assert "pytest started" in captured.out
    assert "Test run exceeded 2s" in captured.err
