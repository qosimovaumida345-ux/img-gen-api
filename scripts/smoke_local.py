# language: Python, file: scripts/smoke_local.py, purpose: spawn uvicorn, hit /health + POST /v1/images/generations, write results to file
import subprocess, sys, time, urllib.request, urllib.error, json, os

lines = []
env = dict(os.environ, GEMINI_PROVIDER="mock", API_KEY="test-key", OUTPUT_DIR="outputs", PORT="8099")
proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", "8099"],
                        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    health = None
    for _ in range(40):
        time.sleep(0.5)
        try:
            with urllib.request.urlopen("http://127.0.0.1:8099/health", timeout=2) as r:
                health = r.status, r.read().decode()
                break
        except Exception:
            continue
    lines.append(f"HEALTH: {health}")

    req = urllib.request.Request(
        "http://127.0.0.1:8099/v1/images/generations",
        data=json.dumps({"prompt": "a red fox in snow", "n": 1}).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer test-key"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.loads(r.read())
            lines.append(f"GEN_STATUS: {r.status}")
            lines.append(f"GEN_BODY: {json.dumps(body)[:300]}")
    except urllib.error.HTTPError as e:
        lines.append(f"GEN_HTTP_ERROR: {e.code} {e.read().decode(errors='replace')[:300]}")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
    lines.append("SERVER_STOPPED")

with open("smoke_result.txt", "w", encoding="utf-8") as f:
    f.write("\n".join(lines))
