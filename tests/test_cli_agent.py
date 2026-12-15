"""The CLI a coding agent drives: deploy options, events, machine, pool, skill.

The agent reads skills/sursumai/SKILL.md and runs these commands, so every
flag the skill teaches has to reach the API with the field name the API reads.
No HTTP leaves the test: `_http` is a fake that records what was sent.
"""
import argparse
import importlib.machinery
import importlib.util
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "sursumai" / "bin" / "sursumai"
SKILL = ROOT / "skills" / "sursumai" / "SKILL.md"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    loader = importlib.machinery.SourceFileLoader("sursumai_cli_agent", str(CLI))
    spec = importlib.util.spec_from_loader("sursumai_cli_agent", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    sent = []
    replies = {}

    def fake_http(method, path, payload=None, token=None, timeout=30.0):
        sent.append((method, path, payload))
        for prefix, reply in replies.items():
            if path.startswith(prefix):
                return 200, reply(path, payload) if callable(reply) else reply
        return 200, {}

    monkeypatch.setattr(mod, "_http", fake_http)
    monkeypatch.setattr(mod, "_load_token", lambda: "tok")
    mod.sent, mod.replies = sent, replies
    return mod


def run(cli, argv):
    args = cli.build_parser().parse_args(argv)
    cli.COMMANDS[args.command](args)


def test_deploy_sends_the_tuning_the_skill_teaches(cli):
    cli.replies["/deploys"] = {"id": "d1"}
    run(cli, ["deploy", "unsloth/Qwen3-8B-GGUF:Q4_K_M", "--no-wait", "--name", "chat",
              "--mtp", "--thinking", "off", "--parallel", "4", "--kv-cache", "q8_0",
              "--max-model-len", "8192", "--machine", "m1"])
    method, path, body = cli.sent[0]
    assert (method, path) == ("POST", "/deploys")
    assert body["runtime"] == "llama"
    assert body["max_model_len"] == 8192
    assert body["name"] == "chat" and body["mtp"] is True and body["thinking"] == "off"
    assert body["parallel"] == 4 and body["kv_cache"] == "q8_0" and body["machine_id"] == "m1"


def test_deploy_leaves_unset_tuning_to_the_runtime(cli):
    cli.replies["/deploys"] = {"id": "d1"}
    run(cli, ["deploy", "Qwen/Qwen3-8B", "--no-wait"])
    body = cli.sent[0][2]
    assert body["runtime"] == "vllm"
    for field in ("name", "mtp", "thinking", "parallel", "kv_cache", "gpu_memory_utilization",
                  "temperature", "machine_id"):
        assert field not in body, field


def test_every_field_the_cli_sends_is_one_the_api_reads():
    app = (ROOT / "central" / "app.py").read_text(encoding="utf-8")
    block = app[app.index("class DeployRequest"):app.index("class RedeployRequest")]
    fields = set(re.findall(r"^\s+(\w+):", block, re.M))
    src = CLI.read_text(encoding="utf-8")
    sent = set(re.findall(r'\("\w+", "(\w+)"\)', src[src.index("def cmd_deploy"):src.index("def _wait_for_deploy")]))
    assert sent and sent <= fields, sent - fields


def test_events_print_oldest_first(cli, capsys):
    cli.replies["/deploys/d1/events"] = [
        {"status": "healthy", "error": None, "at": "2026-12-10T10:05"},
        {"status": "failed", "error": "needs more memory", "at": "2026-12-10T10:01"},
    ]
    cli.replies["/deploys/d1"] = {"id": "d1"}
    run(cli, ["events", "d1"])
    out = capsys.readouterr().out.splitlines()
    assert out[0].endswith("failed — needs more memory")
    assert out[1].endswith("healthy")


def test_machine_reports_fit_for_a_model(cli, capsys):
    cli.replies["/meta/capabilities"] = {"gpu": True, "docker": True, "vllm": True,
                                         "vram_total_mb": 24576, "vram_free_mb": 20480,
                                         "recommended_runtime": "vllm"}
    cli.replies["/meta/model_fit"] = {"ok": True, "fits": False, "message": "it will not fit"}
    run(cli, ["machine", "--model", "Qwen/Qwen3-32B"])
    out = capsys.readouterr().out
    assert "24.0 GB VRAM" in out and "it will not fit" in out
    fit_path = next(p for _, p, _ in cli.sent if p.startswith("/meta/model_fit"))
    assert "model=Qwen%2FQwen3-32B" in fit_path and "runtime=vllm" in fit_path


def test_pool_create_resolves_ids_and_keeps_the_order(cli):
    cli.replies["/deploys/"] = lambda path, _: {"id": path.rsplit("/", 1)[1] + "-full"}
    cli.replies["/pools"] = {"id": "p1", "name": "assistant"}
    run(cli, ["pool", "create", "assistant", "--models", "small,large", "--mode", "classifier"])
    body = next(b for m, p, b in cli.sent if (m, p) == ("POST", "/pools"))
    assert body == {"name": "assistant", "model_ids": ["small-full", "large-full"], "mode": "classifier"}


def test_pool_create_needs_two_models(cli):
    with pytest.raises(cli.CliError):
        run(cli, ["pool", "create", "x", "--models", "only"])


def test_skill_install_goes_where_each_agent_looks(cli, tmp_path, capsys):
    claude, codex = tmp_path / ".claude", tmp_path / ".codex"
    claude.mkdir()                                     # Claude Code is here, Codex is not
    cli.SKILL_SOURCE = SKILL
    cli.SKILL_HOMES = {"Claude Code": claude / "skills", "Codex": codex / "skills"}
    run(cli, ["skill", "install"])
    assert (claude / "skills" / "sursumai" / "SKILL.md").read_text() == SKILL.read_text()
    assert not codex.exists()


def test_skill_without_any_agent_points_at_the_file(cli, tmp_path, capsys):
    cli.SKILL_SOURCE = SKILL
    cli.SKILL_HOMES = {"Claude Code": tmp_path / "none" / "skills"}
    run(cli, ["skill"])
    out = capsys.readouterr()
    assert str(SKILL) in out.out + out.err


def test_the_skill_only_teaches_commands_that_exist(cli):
    text = SKILL.read_text(encoding="utf-8")
    assert text.startswith("---\nname: sursumai\ndescription: ")
    parser = cli.build_parser()
    commands = set(parser._subparsers._group_actions[0].choices)
    for line in re.findall(r"^sursumai ([a-z]+)[^\n]*$", text, re.M):
        assert line in commands, line
    for cmd, flag in re.findall(r"sursumai (\w+)[^\n`]*?(--[a-z-]+)", text):
        sub = parser._subparsers._group_actions[0].choices[cmd]
        assert flag in sub._option_string_actions, f"sursumai {cmd} {flag}"


def test_the_site_serves_the_same_skill():
    """sursumai.com/skill.md is what "Read https://sursumai.com/skill.md" hands an
    agent; a copy that drifted would teach it commands the CLI no longer has."""
    assert (ROOT / "site" / "skill.md").read_text(encoding="utf-8") == SKILL.read_text(encoding="utf-8")
