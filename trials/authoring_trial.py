"""Scores the local model on the authoring request set (SIM-SC07), through the real gateway and the real service.

    python trials/authoring_trial.py [ID ...] [--upstream http://127.0.0.1:8001/v1 --model qwen-small]

Starts its own gateway on a spare loopback port with only the scenario route on, and stops it. The engine's
service runs in this process on a temporary folder. No target is contacted. Needs the local model running.
The result is written to trials/results/authoring.json.
"""

import argparse
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sim_agent.authoring.gateway import Gateway  # noqa: E402
from sim_agent.authoring import exam  # noqa: E402
from sim_agent.guardrails.settings import Settings  # noqa: E402
from sim_agent.executors.artillery import Artillery  # noqa: E402

GATEWAY = Path(os.environ.get("SIM_AGENT_GATEWAY_PATH") or r"D:\Yousef\ai-gateway")
KEY_FILE = Path(os.environ.get("SIM_AGENT_VLLM_KEY_FILE") or r"D:\Yousef\GRC\ai-gateway\.env")


def start_gateway(upstream: str = "http://127.0.0.1:8000/v1", model: str = "qwen", model_key: str | None = None) -> tuple[subprocess.Popen, str, str]:
    """The real gateway with only the scenario route on. The model's key goes to that process and nowhere else."""
    if model_key is None:
        model_key = next((line.split("=", 1)[1].strip() for line in KEY_FILE.read_text(encoding="utf-8").splitlines() if line.startswith("LOCAL_UPSTREAM_API_KEY=")), "")
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    secret = secrets.token_hex(32)
    env = {**os.environ, "GATEWAY_HOST": "127.0.0.1", "GATEWAY_PORT": str(port), "GATEWAY_MASTER_KEY": secret, "LOCAL_UPSTREAM_MODELS": model, "LOCAL_UPSTREAM_MODEL": "",
           "LOCAL_UPSTREAM_BASE_URL": upstream, "LOCAL_UPSTREAM_API_KEY": model_key, "SCENARIO_ENABLED": "true", "SCENARIO_PAUSED": "false", "SCENARIO_LOCAL_MODEL": model, "SCENARIO_MAX_TOKENS": os.environ.get("SCENARIO_MAX_TOKENS", "3000"),
           "ADVISER_ENABLED": "false", "ADVISER_EXTERNAL_MODEL": "", "GLM_API_KEY": "", "OPENAI_API_KEY": "", "GEMINI_API_KEY": ""}
    process = subprocess.Popen([sys.executable, str(GATEWAY / "gateway_server.py")], cwd=GATEWAY, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        time.sleep(0.1)
        try:
            httpx.get(url + "/health", trust_env=False)
            return process, url, secret
        except httpx.HTTPError:
            if process.poll() is not None:
                break
    process.kill()
    raise SystemExit("The gateway did not start.")


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser()
    parser.add_argument("ids", nargs="*")
    parser.add_argument("--upstream", default="http://127.0.0.1:8001/v1")
    parser.add_argument("--model", default="qwen-small")
    args = parser.parse_args()
    process, url, secret = start_gateway(args.upstream, args.model, "none" if args.model != "qwen" else None)

    def told(done, of, last):
        print(f"{'ok   ' if last['right'] else 'WRONG'} {done:2}/{of} {last['id']:18} {last['replies'] or ''} {last['seconds']:5}s  {'; '.join(last['wrong'])}", flush=True)
    try:
        model, results = exam.run(Gateway(url, secret), Artillery(), Settings(), told=told, only=args.ids)
    finally:
        process.kill()
        process.wait()
    found = exam.verdict(results)
    print(json.dumps({"model": model, "instruction": exam.instruction(), **found}))
    if not args.ids:
        (ROOT / "trials/results/authoring.json").write_text(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M"), "model": model, "instruction": exam.instruction(), "score": found, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
    return 0 if found["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
