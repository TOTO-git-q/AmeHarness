"""Run a local CLI turn in an isolated Hub and retain the evidence under .tmp/."""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from conftest import fake_adapters


def main():
    adapters = fake_adapters()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--adapter", choices=sorted(adapters), default="fake-codex")
    parser.add_argument("--text", default="请读取这条本地施工工单并回复。")
    args = parser.parse_args()

    scratch = ROOT / ".tmp" / "cli-lab"
    scratch.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=scratch))
    hub, project = run_dir / "hub", run_dir / "project"
    hub.mkdir()
    project.mkdir()
    (hub / "adapters.json").write_text(json.dumps(adapters), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("HARNESS_BOARD_")}
    env.update(HARNESS_HUB_DIR=str(hub), PYTHONDONTWRITEBYTECODE="1")
    print(f"Evidence: {run_dir}", flush=True)

    def hb(*argv):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "board.py"), *argv],
            cwd=project, env=env, capture_output=True,
        )
        (run_dir / f"{argv[0]}.json").write_bytes(result.stdout)
        if result.stderr:
            (run_dir / f"{argv[0]}.stderr").write_bytes(result.stderr)
        result.check_returncode()
        return json.loads(result.stdout)

    session = hb("init", "--cwd", str(project), "--title", "CLI lab")["session"]["id"]
    hb("seat", "worker", "-s", session, "--harness", args.adapter, "--access", "read")
    reply = hb("run", "-s", session, "--seat", "worker", "--wait", "--text", args.text)
    state = hb("state", "-s", session)
    turn = reply["turn"]
    delivered = json.loads((hub / "fake_store" / "calls" / turn["id"] / "fake_call.json").read_text(encoding="utf-8"))
    current = next(t for t in state["turns"] if t["id"] == turn["id"])
    print(json.dumps({"adapter": args.adapter, "turn": turn["id"], "status": current["status"],
                      "task_text_received": args.text in delivered["prompt"]}, indent=2))
    return 0 if current["status"] == "done" and args.text in delivered["prompt"] else 1


if __name__ == "__main__":
    sys.exit(main())
