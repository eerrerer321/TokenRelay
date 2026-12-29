"""工具設定頁產生的指令：用 node 執行 app.js 裡真正的產生函式，再用 PowerShell 實際跑，不只比對文字。"""

import json
import os
import shutil
import subprocess

import pytest

from app.main import STATIC_DIR

NODE, POWERSHELL = shutil.which("node"), shutil.which("powershell")
pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能執行 app.js")


def generate(expression: str) -> str:
    js = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    functions = js[js.index("function psQuote"):js.index("function renderSetup")]
    program = f'const location = {{ origin: "https://relay.test" }};\n{functions}\nprocess.stdout.write({expression});'
    return subprocess.run([NODE, "-"], input=program, capture_output=True, encoding="utf-8", check=True, timeout=30).stdout


def test_each_tool_keeps_its_own_key():
    """OpenCode 和 Codex 共用同一個環境變數的話，後設定的那把會連另一個工具的扣款帳號一起換掉。"""
    opencode = generate('opencodeInstallScript("m") + opencodeConfig("m")')
    codex = generate('codexInstallScript("m") + codexConfig("m")')
    assert "RELAY_API_KEY" in opencode and "RELAY_CODEX_API_KEY" not in opencode
    assert "RELAY_CODEX_API_KEY" in codex and "RELAY_API_KEY" not in codex


def test_image_support_is_declared_only_when_the_model_accepts_images():
    """OpenCode 沒標明就會默默丟掉圖片（2026-12-29 用 2.5.1 實測）；不收圖的模型則不能標。"""
    for tool, marker in (("opencode", "modalities"), ("hermes", "supports_vision")):
        for kind in ("InstallScript", "Config"):
            assert marker in generate(f'{tool}{kind}("m", undefined, true)')
            assert marker not in generate(f'{tool}{kind}("m", undefined, false)')


@pytest.mark.parametrize("model, expected", [("deepseek-v4.1-flash", "deepseek-v4.1-flash"), ("Team Model", "'Team Model'")])
def test_hermes_command_quotes_only_when_needed(model, expected):
    assert generate(f"hermesRun({json.dumps(model)})") == f"hermes -m {expected} --provider tokenrelay"


@pytest.mark.skipif(POWERSHELL is None or os.name != "nt", reason="需要 Windows PowerShell")
def test_opencode_command_keeps_other_models_and_options(tmp_path):
    config = tmp_path / ".config" / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True)
    old_model = {"name": "old", "limit": {"context": 1000}}
    config.write_text(json.dumps({"theme": "dark", "provider": {
        "other": {"name": "Other"},
        "tokenrelay": {"options": {"baseURL": "https://old/v1", "timeout": 5}, "models": {"old": old_model}}}}), encoding="utf-8")

    # 不問 key，也不能寫進真正的使用者環境變數
    script = generate('opencodeInstallScript("new.model", ["low", "high"], true)')
    script = script.replace("Read-Host '請貼上本站 API Key（輸入會隱藏，不寫入歷史）' -AsSecureString",
                            "ConvertTo-SecureString 'sk-test' -AsPlainText -Force").replace("'User')", "'Process')")
    assert "Read-Host" not in script and "'User'" not in script
    path = tmp_path / "run.ps1"
    path.write_text(script, encoding="utf-8-sig")
    subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)], check=True,
                   capture_output=True, timeout=60, env={**os.environ, "USERPROFILE": str(tmp_path)})

    result = json.loads(config.read_text(encoding="utf-8"))
    relay = result["provider"]["tokenrelay"]
    assert result["theme"] == "dark" and result["provider"]["other"] == {"name": "Other"}
    assert relay["options"] == {"baseURL": "https://relay.test/v1", "timeout": 5, "apiKey": "{env:RELAY_API_KEY}"}
    assert relay["models"] == {"old": old_model, "new.model": {"name": "new.model", "variants": {
        "low": {"reasoningEffort": "low"}, "high": {"reasoningEffort": "high"}},
        "modalities": {"input": ["text", "image"], "output": ["text"]}}}
    assert len(list(config.parent.glob("*.bak"))) == 1
