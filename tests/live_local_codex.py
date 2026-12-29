# SPDX-License-Identifier: Apache-2.0
"""Isolated CI exercise of a real Codex thread using loopback inference.

No credential flow. The production dispatcher still requires ChatGPT.
"""

import argparse
import ast
import json
import os
from pathlib import Path
import platform
import re
import sys
import tempfile
from urllib.request import build_opener, ProxyHandler


SCRIPTS = Path(__file__).resolve().parents[1] / "skills/autshift/scripts"
sys.path.insert(0, str(SCRIPTS))
import codex_api
import dispatcher
import process_host


MODEL = "qwen3:4b-instruct"
PROVIDER = "autshift_local"
ENDPOINT = "http://127.0.0.1:11434"


def require(condition):
    if not condition:
        raise RuntimeError("local chat validation failed")


def problem():
    source = (SCRIPTS / "dispatcher.py").read_text(encoding="utf-8")
    lines = [line.strip() for line in source.splitlines() if line.strip().startswith("per_job.")]
    require(lines == ["per_job.cpu_percent //= slots", "per_job.memory_mib //= slots"])
    return (
        "Refactor this Python budget splitter used in AutShift's dispatcher.\n"
        "The existing calls are:\n" + "\n".join(lines) +
        "\nExtract a shared function per_slot(total, slots). Both arguments are "
        "positive integers. The result must be an integer rounded down, never exceeding "
        "the total when multiplied by slots. Use a single built-in integer operator. "
        "For example, the inputs 41 and 2 give 20, and 5 and 8 give 0. "
        "Respond with a single line of Python replacing the blank in this function. "
        "No prose, tests or imports.\n\ndef per_slot(total, slots):\n    return ____"
    )


def verify_expression(answer):
    """Match the syntax of the submitted expression without running model output."""
    require(isinstance(answer, str) and 0 < len(answer) <= 4096)
    code = answer.strip()
    if "```" in code:
        require(code.count("```") == 2)
        code = code.split("```")[1].strip()
        if code.partition("\n")[0].lower() in {"py", "python", "python3"}:
            code = code.partition("\n")[2].strip()
    elif "`" in code:
        require(code.count("`") == 2)
        code = code.split("`")[1].strip()
    if code.startswith("def "):
        tree = ast.parse(code)
        require(len(tree.body) == 1 and isinstance(tree.body[0], ast.FunctionDef))
        function = tree.body[0]
        signature = ast.parse("def per_slot(total, slots): pass").body[0]
        require(not function.decorator_list and not function.returns and
                ast.dump(function.args) == ast.dump(signature.args))
        require(function.name == "per_slot" and len(function.body) == 1
                and isinstance(function.body[0], ast.Return))
        body = function.body[0].value
    else:
        body = ast.parse(code.removeprefix("return ").strip(), mode="eval").body
    require(ast.dump(body) == ast.dump(ast.parse("total // slots", mode="eval").body))


def local_thread(client, cwd):
    # This fixture has its own fixed provider and a fresh CODEX_HOME. Do not
    # spoof account/read, alter Client.open or attach to a user's thread.
    result = client._rpc("thread/start", {
        "model": MODEL, "modelProvider": PROVIDER, "cwd": str(cwd), "ephemeral": False,
        "sandbox": "read-only", "approvalPolicy": "never", "approvalsReviewer": "user",
        "baseInstructions": "You write Python expressions. Follow the user's output format exactly.",
        "config": {"web_search": "disabled", "mcp_servers": {}},
    })
    thread = result["thread"]
    require(result["model"] == MODEL and result["modelProvider"] == PROVIDER
            and thread["modelProvider"] == PROVIDER and not thread.get("turns")
            and result["approvalPolicy"] == "never" and codex_api._permitted(result["sandbox"], cwd, False)
            and os.path.samefile(thread["cwd"], cwd) and os.path.samefile(result["cwd"], cwd))
    key = codex_api._id(thread["id"])
    client._dirs[key] = cwd
    return key


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--codex", required=True, type=Path)
    parser.add_argument("--expect-arch", choices=("arm64", "x86_64"), required=True)
    parser.add_argument("--cgroup-root", type=Path)
    parser.add_argument("--portable", action="store_true")
    args = parser.parse_args()
    stage = "environment"
    try:
        machine = platform.machine().lower().replace("aarch64", "arm64")
        require(sys.platform in ("darwin", "linux") and args.expect_arch == machine)
        require(args.codex.is_absolute() and args.codex.is_file())
        require(args.portable == (sys.platform == "darwin") and
                bool(args.cgroup_root) == (sys.platform == "linux"))
        require(os.environ.get("GITHUB_ACTIONS") == "true")
        prompt = problem()
        with tempfile.TemporaryDirectory(prefix="local-codex-") as directory:
            home = Path(directory).resolve()
            cwd = home / "exercise"
            cwd.mkdir()
            profile = home / "profile"
            profile.mkdir(mode=0o700)
            env = dict(PATH=os.environ["PATH"], HOME=str(home), CODEX_HOME=str(profile),
                       LANG="en_US.UTF-8", NO_PROXY="127.0.0.1,localhost")
            os.environ.clear()
            os.environ.update(env)
            (profile / "config.toml").write_text(
                f'model_provider = "{PROVIDER}"\nmodel = "{MODEL}"\n'
                'cli_auth_credentials_store = "file"\n'
                f'[model_providers.{PROVIDER}]\nname = "Local CI"\n'
                f'base_url = "{ENDPOINT}/v1"\nwire_api = "responses"\n'
                'stream_idle_timeout_ms = 480000\n'
                'requires_openai_auth = false\nsupports_websockets = false\n',
                encoding="utf-8")
            argv = dispatcher.server_args(args.codex)
            argv[argv.index('model_provider="openai"')] = f'model_provider="{PROVIDER}"'
            argv.extend(["--disable", "shell_tool", "-c", "skills.include_instructions=false"])
            stage = "start"
            with process_host.limited_process(argv, cwd, 50, 1536, cgroup_root=args.cgroup_root) as proc:
                client = codex_api.Client(proc, timeout=60)
                require(not client.enabled_servers(cwd))
                stage = "thread"
                thread = local_thread(client, cwd)
                stage = "turn"
                turn = client.start(thread, prompt)
                stage = "completion"
                # Hosted Intel Macs run inference on CPU and can take several
                # minutes to process the initial Codex context. The Linux unit
                # has a shorter RuntimeMaxSec budget.
                answer = client.wait(thread, turn, 450 if sys.platform == "darwin" else 220)
                stage = "status"
                if answer["status"] in ("failed", "interrupted"):
                    stage = "turn_" + answer["status"]
                require(answer["status"] == "completed")
                stage = "history"
                history = client.read(thread)
                require(history["id"] == thread and len(history["turns"]) == 1)
                row = history["turns"][0]
                require(row["id"] == turn and row["status"] == "completed")
                require(all(item["type"] in ("reasoning", "userMessage", "agentMessage")
                            for item in row["items"]))
                messages = [item["text"] for item in row["items"] if item["type"] == "agentMessage"
                            and item.get("phase") in (None, "final_answer")]
                require(messages and messages[-1] == answer["text"] and not row.get("error"))
                stage = "expression"
                try:
                    verify_expression(answer["text"])
                except (RuntimeError, ValueError, SyntaxError):
                    # Restrict diagnostics to budget identifiers and Python punctuation.
                    tokens = re.findall(r"\b(?:return|def|total|slots|int|math|floor|per_slot)\b|[=(),:+*/`%-]",
                                        answer["text"][:4096])
                    print(json.dumps({"syntax": tokens[:60], "length": len(answer["text"]),
                                      "message_lengths": list(map(len, messages[:32]))}))
                    raise
                stage = "shutdown"
                proc.stdin.close()
                require(proc.wait(timeout=15) == 0)
                hard = proc.limits["cpu_hard_cap"] and proc.limits["memory_enforced"]
                require(hard == (sys.platform == "linux"))
            stage = "inference"
            with build_opener(ProxyHandler({})).open(ENDPOINT + "/api/ps", timeout=10) as response:
                models = json.load(response)["models"]
            require(any(entry["name"] == MODEL for entry in models) and not list(cwd.iterdir()))
        print(json.dumps({"passed": True, "os": sys.platform, "arch": machine, "model": MODEL,
                          "provider": "ollama", "hard_limits": hard, "turn_completed": True,
                          "history_matches": True, "budget_expression_verified": True}))
        return 0
    except Exception as exc:
        import traceback
        location = traceback.extract_tb(exc.__traceback__)[-1]
        print(json.dumps({"passed": False, "stage": stage, "error": type(exc).__name__,
                          "module": Path(location.filename).name, "line": location.lineno}))
        return 1


if __name__ == "__main__":
    sys.exit(main())
