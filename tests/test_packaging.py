"""Tests of the packaged program.

The command is installed as `sureforge-1min` and answers `--version` and
`--help` without settings, network or account. The package is also built and
installed into an empty folder here and used from there, so that a fault that
only shows up outside a clone is found.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import server

REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORED = shutil.ignore_patterns(
    ".git",
    ".venv",
    "__pycache__",
    "*.egg-info",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "build",
    "dist",
)


def _package_version() -> str:
    """Return the version the project declares."""
    with open(REPO_ROOT / "pyproject.toml", "rb") as handle:
        return str(tomllib.load(handle)["project"]["version"])


def test_version_prints_the_package_version(capsys):
    """The version of the package is the answer of --version."""
    server.main(["--version"])

    printed = capsys.readouterr().out.strip()

    assert printed == server.gateway_version()
    assert printed == _package_version()


def test_help_is_plain_text(capsys):
    """The answer of --help is plain text that names the command."""
    server.main(["--help"])

    printed = capsys.readouterr().out

    assert printed.startswith("Usage:")
    assert "\x1b[" not in printed
    assert "sureforge-1min" in printed
    assert "--version" in printed
    assert "--help" in printed


def test_help_works_without_settings(capsys):
    """The answer of --help needs no setting of the gateway."""
    server.main(["--help"])

    printed = capsys.readouterr().out

    assert "127.0.0.1" in printed


def test_version_and_help_use_no_network(monkeypatch):
    """Neither answer of the command touches the network."""

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the command must not use the network")

    monkeypatch.setattr(server, "get_session", refuse)
    monkeypatch.setattr(server.requests.Session, "request", refuse)
    monkeypatch.setattr(server.requests.Session, "get", refuse)
    monkeypatch.setattr(server.requests.Session, "post", refuse)

    server.main(["--version"])
    server.main(["--help"])


def test_both_command_names_are_installed():
    """The new name and the old one are both installed."""
    with open(REPO_ROOT / "pyproject.toml", "rb") as handle:
        scripts = tomllib.load(handle)["project"]["scripts"]

    assert scripts["sureforge-1min"] == "server:main"
    assert scripts["one-min-ai-gateway"] == "server:main"


def _setuptools_is_recent() -> bool:
    """Tell whether the build backend of the environment is new enough."""
    try:
        from importlib import metadata

        return int(metadata.version("setuptools").split(".")[0]) >= 77
    except Exception:
        return False


def _install(source: Path, target: Path) -> None:
    """Build the package of a source tree and install it into an empty folder."""
    command = [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--no-deps",
        "--disable-pip-version-check",
        "--target",
        str(target),
    ]
    if _setuptools_is_recent():
        # The build backend of the environment is good enough; no download.
        command.append("--no-build-isolation")
    command.append(str(source))
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=600)


def _mock_upstream() -> HTTPServer:
    """Serve the answers of the upstream the gateway talks to."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = json.dumps(
                {"models": [{"id": "gpt-4o-mini", "name": "GPT-4o mini"}]}
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            body = json.dumps(
                {
                    "success": True,
                    "aiRecord": {
                        "status": "COMPLETED",
                        "aiRecordDetail": {"resultObject": ["Hello from the mock."]},
                    },
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: Any) -> None:
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _files_below(folder: Path) -> set[str]:
    """List the files of a folder and of the folders under it."""
    return {
        str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file()
    }


def _free_port() -> int:
    """Return a port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def test_the_installed_package_is_used_outside_the_source_tree(tmp_path):
    """The built package works in an empty folder, away from the clone."""
    source = tmp_path / "source"
    shutil.copytree(REPO_ROOT, source, ignore=IGNORED)
    installed = tmp_path / "installed"
    installed.mkdir()

    _install(source, installed)

    command = installed / "bin" / "sureforge-1min"
    assert command.is_file(), "the command sureforge-1min is not installed"

    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(installed)
    environment["PYTHONDONTWRITEBYTECODE"] = "1"

    version = subprocess.run(
        [str(command), "--version"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
    )
    assert version.returncode == 0
    assert version.stdout.strip() == _package_version()

    help_text = subprocess.run(
        [str(command), "--help"],
        capture_output=True,
        text=True,
        env=environment,
        timeout=120,
    )
    assert help_text.returncode == 0
    assert help_text.stdout.startswith("Usage:")

    upstream = _mock_upstream()
    gateway_port = _free_port()
    environment.update(
        {
            "ONE_MIN_API_BASE_URL": f"http://127.0.0.1:{upstream.server_address[1]}",
            "HOST": "127.0.0.1",
            "PORT": str(gateway_port),
        }
    )
    files_before = _files_below(installed)
    gateway = subprocess.Popen(
        [str(command)],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        answer = None
        for _ in range(100):
            if gateway.poll() is not None:
                break
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{gateway_port}/healthz", timeout=2
                ) as response:
                    if response.status == 200:
                        answer = json.loads(response.read())
                        break
            except Exception:
                time.sleep(0.2)
        assert answer is not None, "the installed gateway did not start"
        assert answer["version"] == _package_version()

        request = urllib.request.Request(
            f"http://127.0.0.1:{gateway_port}/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "Say hello."}],
                }
            ).encode("utf-8"),
            headers={
                "Authorization": "Bearer test-key",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            completion = json.loads(response.read())
        assert completion["choices"][0]["message"]["content"] == "Hello from the mock."
    finally:
        gateway.terminate()
        gateway.wait(timeout=30)
        upstream.shutdown()
        upstream.server_close()

    assert _files_below(installed) == files_before, (
        "the installed folder was written to while the program ran"
    )
