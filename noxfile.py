import os

import nox

PYTHON_VERSIONS = ["3.11", "3.12", "3.13"]

nox.options.sessions = ["tests", "lint", "plugin"]


@nox.session(python=PYTHON_VERSIONS)
def tests(session: nox.Session) -> None:
    """Offline Python tests; pass pytest paths/options after `--`."""
    session.install(".[dev]")
    targets = session.posargs or ["tests"]
    session.run("python", "-m", "pytest", *targets)


@nox.session(python="3.12")
def lint(session: nox.Session) -> None:
    session.install("ruff>=0.15,<0.17")
    session.run(
        "python",
        "-m",
        "ruff",
        "check",
        "src",
        "tests",
        "scripts/benchmark.py",
        "noxfile.py",
    )


@nox.session(venv_backend="none")
def plugin(session: nox.Session) -> None:
    session.run(
        "node",
        "--test",
        "tests/plugin/opencode-plugin.test.mjs",
        external=True,
    )


@nox.session(name="installer-syntax", venv_backend="none")
def installer_syntax(session: nox.Session) -> None:
    if os.name == "nt":
        command = """
$errors = $null
$scripts = @(
  'scripts/install.ps1',
  'scripts/uninstall.ps1',
  'scripts/test.ps1',
  'tests/smoke/windows-portable-smoke.ps1'
)
foreach ($script in $scripts) {
  [void][System.Management.Automation.Language.Parser]::ParseFile(
    (Resolve-Path $script), [ref]$null, [ref]$errors
  )
}
if ($errors.Count) { $errors; exit 1 }
"""
        session.run("pwsh", "-NoProfile", "-Command", command, external=True)
    else:
        for script in (
            "scripts/install.sh",
            "scripts/uninstall.sh",
            "tests/smoke/unix-portable-smoke.sh",
            "tests/smoke/unix-install-resume.sh",
        ):
            session.run("bash", "-n", script, external=True)


@nox.session(name="installer-resume", venv_backend="none")
def installer_resume(session: nox.Session) -> None:
    """No-network interrupted-install regression for Linux/macOS."""
    if os.name == "nt":
        session.skip("Unix installer regression only")
    session.run("bash", "tests/smoke/unix-install-resume.sh", external=True)


@nox.session(venv_backend="none")
def smoke(session: nox.Session) -> None:
    """Real install/upgrade/uninstall; downloads dependencies and uses an isolated root."""
    if os.name == "nt":
        session.run(
            "pwsh",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            "tests/smoke/windows-portable-smoke.ps1",
            external=True,
        )
    else:
        session.run("bash", "tests/smoke/unix-portable-smoke.sh", external=True)


@nox.session(python="3.12")
def live(session: nox.Session) -> None:
    """Opt-in live anonymous Bilibili health probe."""
    session.install(".")
    session.run("python", "-m", "optogram.cli", "doctor", "--live", *session.posargs)
