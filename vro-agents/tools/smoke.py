"""End-to-end smoke test of a RUNNING canonical API over real HTTP (stdlib only).

    python -m tools.smoke --url http://127.0.0.1:8000      # against Docker Compose or any dev deployment
    python -m tools.smoke --serve                          # start the same ASGI entrypoint the Dockerfile starts, test it, stop it

Uses development tokens and synthetic scenarios, so it only works where VRO_DEV_AUTH=1. It writes synthetic records to the target.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPONSOR, ANALYST, SENIOR = "dev.smoke_sp.sponsor", "dev.smoke_an.analyst", "dev.smoke_sr.senior_analyst"


def docker_command() -> list[str]:
    """The Dockerfile's CMD, so the smoke test cannot drift from what the container runs."""
    m = re.search(r"^CMD (\[.*\])\s*$", (ROOT / "Dockerfile").read_text(), re.M)
    if not m:
        raise SystemExit("Dockerfile has no exec-form CMD")
    return json.loads(m.group(1))


def call(base: str, method: str, path: str, token: str = "", body: dict | None = None) -> tuple[int, bytes]:
    req = urllib.request.Request(base + path, method=method, data=None if body is None else json.dumps(body).encode())
    req.add_header("content-type", "application/json")
    if token:
        req.add_header("authorization", "Bearer " + token)
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def expect(base: str, status: int, method: str, path: str, token: str = "", body: dict | None = None) -> bytes:
    got, raw = call(base, method, path, token, body)
    if got != status:
        raise SystemExit(f"FAIL {method} {path}: expected {status}, got {got}: {raw[:500]!r}")
    print(f"ok  {got} {method} {path}")
    return raw


def wait_for_state(base: str, cid: str, state: str, timeout_s: float = 90) -> dict:
    """With a job queue the workflow advances in a worker, so poll."""
    deadline = time.monotonic() + timeout_s
    while True:
        view = json.loads(call(base, "GET", f"/v1/cases/{cid}", ANALYST)[1])
        if view["case"]["state"] == state and view["documents"]:
            print(f"ok  case reached {state}")
            return view
        if time.monotonic() > deadline:
            raise SystemExit(f"FAIL case stayed in {view['case']['state']}, expected {state}")
        time.sleep(0.5)


def run(base: str) -> None:
    expect(base, 200, "GET", "/healthz")
    ready = json.loads(expect(base, 200, "GET", "/readyz"))
    assert ready["status"] == "ready", ready
    assert b"Vendor Risk Onboarding" in expect(base, 200, "GET", "/"), "UI not served"
    expect(base, 401, "GET", "/v1/cases")
    cid = json.loads(expect(base, 201, "POST", "/v1/dev/scenarios/clean_t2/load", SPONSOR))["case_id"]
    expect(base, 200, "GET", f"/v1/cases/{cid}", ANALYST)
    wait_for_state(base, cid, "TIERING")
    decision = {"decision": "CONFIRM", "rationale": "smoke test confirms the proposed tier"}
    expect(base, 403, "POST", f"/v1/cases/{cid}/gates/G2", ANALYST, decision)
    expect(base, 200, "POST", f"/v1/cases/{cid}/gates/G2", SENIOR, decision)
    wait_for_state(base, cid, "HUMAN_REVIEW")
    expect(base, 200, "GET", f"/v1/cases/{cid}/packet", ANALYST)
    assert json.loads(expect(base, 200, "GET", f"/v1/cases/{cid}/audit", ANALYST))["events"], "no audit events"
    assert any(c["case_id"] == cid for c in json.loads(expect(base, 200, "GET", "/v1/cases", ANALYST))["cases"])
    print("SMOKE PASSED")


def serve_and_run(queue: bool = False) -> None:
    cmd = docker_command()
    assert cmd[:3] == ["python", "-m", "uvicorn"], cmd
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    cmd = [sys.executable, *cmd[1:]]
    cmd[cmd.index("--host") + 1] = "127.0.0.1"
    cmd[cmd.index("--port") + 1] = str(port)
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, "APP_ENV": "local", "VRO_DEV_AUTH": "1", "LLM_PROVIDER": "rules", "VRO_DB_PATH": str(Path(tmp) / "smoke.db"),
               "VRO_JOB_MODE": "queue" if queue else "inline"}
        log = Path(tmp) / "api.log"
        with log.open("w") as out:
            p = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=out, stderr=subprocess.STDOUT)
        base = f"http://127.0.0.1:{port}"
        try:
            for _ in range(120):
                if p.poll() is not None:
                    raise SystemExit("API exited during start-up:\n" + log.read_text())
                try:
                    if call(base, "GET", "/healthz")[0] == 200:
                        break
                except OSError:
                    time.sleep(0.25)
            else:
                raise SystemExit("API did not become healthy:\n" + log.read_text())
            run(base)
        finally:
            p.terminate()
            p.wait(timeout=30)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--serve", action="store_true")
    a = ap.parse_args(argv)
    if a.serve:
        serve_and_run()
        serve_and_run(queue=True)
    else:
        run(a.url.rstrip("/"))


if __name__ == "__main__":
    main()
