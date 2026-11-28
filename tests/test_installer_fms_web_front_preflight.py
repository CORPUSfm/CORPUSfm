"""FMS HTTPS web-front preflight runs before the OData check (packet 1468).

OData is served through the FileMaker Server HTTPS web front. "No HTTP response at all" (TCP/TLS
failure, timeout) and "the web front answered but OData is off" need different operator guidance:
the first must never be told to enable OData. These tests EXECUTE the real Detection blocks lifted
out of the two installers:

- Linux: the bash block runs under the installer's own `set -euo pipefail` with `curl`
  replaced by a stub on PATH that reproduces curl's two output shapes (a status code with exit 0,
  or ``000`` with a non-zero exit when nothing answered).
- Windows: the PowerShell block runs under pwsh with `Code` stubbed per URL (`-1` = nothing
  answered, as the real helper returns).

The stubs' fidelity is itself checked against the real tools on loopback: real `curl` and the real
`Code` helper are pointed at a closed port and at a local HTTP server returning error statuses.

"Before mutation" is proved by the harness: a failing preflight must exit before the sentinel line
that stands in for everything after Detection.
"""

from __future__ import annotations

import http.server
import pathlib
import shutil
import socket
import subprocess
import threading

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_BASH_INSTALLERS = {
    "linux": _ROOT / "installer/linux/install.sh",
}
_PS1 = (_ROOT / "installer/windows/install.ps1").read_text()

_MUTATION = "MUTATION_REACHED"
_ENABLE_ODATA = "Enable it in the"
_WEB_DOWN = "HTTPS web front"
_WEB_URL = "https://localhost/"
_ODATA_URL = "https://localhost/fmi/odata/v4/"

bash = shutil.which("bash")
pwsh = shutil.which("pwsh")
curl = shutil.which("curl")


# ── block extraction (the installers' own text, not a copy) ───────────────────────────────────────

def _bash_block(path: pathlib.Path) -> str:
    text = path.read_text()
    start = text.index("    # FMS WEB-FRONT PREFLIGHT")
    odata = text.index('info "Checking OData API (required', start)
    end = text.index("\n    esac\n", odata) + len("\n    esac\n")
    return text[start:end]


def _ps_block() -> str:
    start = _PS1.index("# FMS WEB-FRONT PREFLIGHT")
    odata = _PS1.index("$odataPre = Code", start)
    last = _PS1.index('else { Die ("OData API is required but not responding', odata)
    return _PS1[start:_PS1.index("\n", last) + 1]


def _ps_code_function() -> str:
    start = _PS1.index("function Code($url) {")
    end = _PS1.index("\n}\n", start) + 3
    return _PS1[start:end]


# ── loopback HTTP server for real-tool fidelity checks ────────────────────────────────────────────

class _StatusHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - stdlib hook name
        self.send_response(int(self.path.strip("/") or 200))
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_):
        pass


@pytest.fixture
def status_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StatusHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def closed_port_url():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return f"http://127.0.0.1:{port}/"


# ── Linux ───────────────────────────────────────────────────────────────────────────────────────

_CURL_STUB = r"""#!/usr/bin/env bash
# Stand-in for curl: record argv, then answer like curl -w "%{http_code}" would.
printf '%s\n' "$*" >> "$CURL_LOG"
url="${@: -1}"
if [[ "$url" == "https://localhost/" ]]; then mode="$WEB_MODE"; else mode="$ODATA_MODE"; fi
case "$mode" in
    refused) printf '000'; exit 7 ;;
    timeout) printf '000'; exit 28 ;;
    *)       printf '%s' "$mode"; exit 0 ;;
esac
"""


def _run_bash(platform: str, tmp_path: pathlib.Path, web: str, odata: str):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "curl"
    stub.write_text(_CURL_STUB)
    stub.chmod(0o755)
    log = tmp_path / "curl.log"
    log.touch()
    harness = tmp_path / "harness.sh"
    harness.write_text(
        "set -euo pipefail\n"
        'info() { echo "INFO $*"; }\nok() { echo "OK $*"; }\ndie() { echo "DIE $*"; exit 1; }\n'
        + _bash_block(_BASH_INSTALLERS[platform])
        + f"echo {_MUTATION}\n"
    )
    env = {"PATH": f"{bindir}:/usr/bin:/bin", "CURL_LOG": str(log),
           "WEB_MODE": web, "ODATA_MODE": odata}
    r = subprocess.run([bash, str(harness)], capture_output=True, text=True, env=env, timeout=30)
    calls = log.read_text().splitlines()
    return r, calls


bash_gate = pytest.mark.skipif(bash is None, reason="bash not available")
platforms = pytest.mark.parametrize("platform", sorted(_BASH_INSTALLERS))


@bash_gate
@platforms
@pytest.mark.parametrize("web", ["refused", "timeout"])
def test_bash_no_web_response_stops_with_web_guidance_before_odata(platform, web, tmp_path):
    r, calls = _run_bash(platform, tmp_path, web=web, odata="200")
    assert r.returncode == 1, r.stdout + r.stderr
    assert _MUTATION not in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and _WEB_DOWN in die[0] and _ENABLE_ODATA not in die[0], die
    assert "000000" not in r.stdout
    assert [c.split()[-1] for c in calls] == [_WEB_URL], "OData must not be probed when the web front is down"


@bash_gate
@platforms
def test_bash_web_answers_odata_disabled_gets_enable_odata_advice(platform, tmp_path):
    r, calls = _run_bash(platform, tmp_path, web="302", odata="404")
    assert r.returncode == 1 and _MUTATION not in r.stdout
    assert "OK FileMaker Server HTTPS web front answered (HTTP 302)" in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and "(HTTP 404)" in die[0] and _ENABLE_ODATA in die[0], die
    assert [c.split()[-1] for c in calls] == [_WEB_URL, _ODATA_URL]


@bash_gate
@platforms
@pytest.mark.parametrize("odata", ["200", "401"])
def test_bash_both_ready_continues(platform, odata, tmp_path):
    r, calls = _run_bash(platform, tmp_path, web="200", odata=odata)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK OData API enabled (HTTP {odata})" in r.stdout
    assert r.stdout.rstrip().endswith(_MUTATION)
    # Each probe keeps the existing bounded deadlines.
    assert len(calls) == 2
    assert all("--connect-timeout 5" in c and "--max-time 15" in c for c in calls), calls


@bash_gate
@platforms
@pytest.mark.parametrize("web", ["401", "404", "500", "502"])
def test_bash_http_error_from_web_front_still_reaches_odata_check(platform, web, tmp_path):
    r, calls = _run_bash(platform, tmp_path, web=web, odata="401")
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK FileMaker Server HTTPS web front answered (HTTP {web})" in r.stdout
    assert r.stdout.rstrip().endswith(_MUTATION)
    assert [c.split()[-1] for c in calls] == [_WEB_URL, _ODATA_URL]


@bash_gate
@platforms
def test_bash_web_front_vanishing_at_odata_check_is_not_called_odata_disabled(platform, tmp_path):
    r, _ = _run_bash(platform, tmp_path, web="200", odata="timeout")
    assert r.returncode == 1 and _MUTATION not in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and _WEB_DOWN in die[0] and _ENABLE_ODATA not in die[0], die


@pytest.mark.skipif(curl is None, reason="curl not available")
def test_real_curl_matches_stub_shapes(closed_port_url, status_server):
    """The stub's two shapes are what the installed curl actually does on loopback."""
    args = [curl, "-sk", "-o", "/dev/null", "-w", "%{http_code}", "--connect-timeout", "5",
            "--max-time", "15"]
    none = subprocess.run(args + [closed_port_url], capture_output=True, text=True, timeout=30)
    assert none.stdout == "000" and none.returncode != 0
    for status in ("401", "404", "500", "502"):
        r = subprocess.run(args + [f"{status_server}/{status}"], capture_output=True, text=True,
                           timeout=30)
        assert (r.stdout, r.returncode) == (status, 0)


# ── Windows ───────────────────────────────────────────────────────────────────────────────────────

ps_gate = pytest.mark.skipif(pwsh is None, reason="pwsh not available")


def _run_ps(tmp_path: pathlib.Path, web: int, odata: int):
    harness = tmp_path / "harness.ps1"
    harness.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$script:calls = @()\n"
        f"function Code($url) {{ $script:calls += $url; if ($url -eq '{_WEB_URL}') {{ return {web} }} "
        f"else {{ return {odata} }} }}\n"
        'function Ok($m) { Write-Output "OK $m" }\n'
        'function Die($m) { Write-Output "DIE $m"; Write-Output ("CALLS " + ($script:calls -join \',\')); exit 1 }\n'
        + _ps_block()
        + 'Write-Output ("CALLS " + ($script:calls -join \',\'))\n'
        + f"Write-Output '{_MUTATION}'\n"
    )
    r = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                       capture_output=True, text=True, timeout=60)
    calls_line = [ln for ln in r.stdout.splitlines() if ln.startswith("CALLS ")]
    calls = calls_line[-1][6:].split(",") if calls_line else []
    return r, calls


@ps_gate
def test_windows_no_web_response_stops_with_web_guidance_before_odata(tmp_path):
    r, calls = _run_ps(tmp_path, web=-1, odata=200)
    assert r.returncode == 1, r.stdout + r.stderr
    assert _MUTATION not in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and _WEB_DOWN in die[0] and "Enable it in the" not in die[0], die
    assert calls == [_WEB_URL]


@ps_gate
def test_windows_web_answers_odata_disabled_gets_enable_odata_advice(tmp_path):
    r, calls = _run_ps(tmp_path, web=302, odata=404)
    assert r.returncode == 1 and _MUTATION not in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and "(HTTP 404)" in die[0] and "FileMaker OData API" in die[0], die
    assert calls == [_WEB_URL, _ODATA_URL]


@ps_gate
@pytest.mark.parametrize("odata", [200, 401])
def test_windows_both_ready_continues(odata, tmp_path):
    r, calls = _run_ps(tmp_path, web=200, odata=odata)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK OData API enabled (HTTP {odata})" in r.stdout
    assert r.stdout.rstrip().endswith(_MUTATION)
    assert calls == [_WEB_URL, _ODATA_URL]


@ps_gate
@pytest.mark.parametrize("web", [401, 404, 500, 502])
def test_windows_http_error_from_web_front_still_reaches_odata_check(web, tmp_path):
    r, calls = _run_ps(tmp_path, web=web, odata=401)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"OK FileMaker Server HTTPS web front answered (HTTP {web})" in r.stdout
    assert calls == [_WEB_URL, _ODATA_URL]


@ps_gate
def test_windows_web_front_vanishing_at_odata_check_is_not_called_odata_disabled(tmp_path):
    r, _ = _run_ps(tmp_path, web=200, odata=-1)
    assert r.returncode == 1 and _MUTATION not in r.stdout
    die = [ln for ln in r.stdout.splitlines() if ln.startswith("DIE ")]
    assert len(die) == 1 and _WEB_DOWN in die[0] and "FileMaker OData API" not in die[0], die


@ps_gate
def test_real_windows_code_helper_matches_stub_shapes(tmp_path, closed_port_url, status_server):
    """The real `Code` helper returns -1 when nothing answers and the true status otherwise."""
    harness = tmp_path / "code.ps1"
    urls = [closed_port_url] + [f"{status_server}/{s}" for s in (401, 404, 500, 502)]
    harness.write_text(
        _ps_code_function()
        + "".join(f"Write-Output (Code '{u}')\n" for u in urls)
    )
    r = subprocess.run([pwsh, "-NoProfile", "-NonInteractive", "-File", str(harness)],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert r.stdout.split() == ["-1", "401", "404", "500", "502"]
