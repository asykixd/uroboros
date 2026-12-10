import asyncio
import hashlib
import importlib.util
import json
import sys
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("hikka_compat", ROOT / "scripts" / "hikka_compat.py")
compat = importlib.util.module_from_spec(spec)
sys.modules["hikka_compat"] = compat
spec.loader.exec_module(compat)

DEMO = (Path(__file__).parent / "hikka" / "demo.py").read_text("utf-8")


def check(source, tmp_path):
    return asyncio.run(compat.check_source(source, tmp_path))


def test_compatible_module(tmp_path):
    status, detail = check(DEMO, tmp_path)
    assert status == compat.OK and detail == "commands: 5"


def test_missing_requirements_are_not_installed(tmp_path):
    source = "# requires: definitely-not-installed-pkg\nimport definitely_not_installed_pkg\nfrom .. import loader\n"
    assert check(source, tmp_path) == (compat.DEPS, "needs packages: definitely-not-installed-pkg")


def test_broken_modules(tmp_path):
    assert check("from ..database import Database\n", tmp_path)[0] == compat.FAIL
    status, detail = check("from .. import loader\nraise SystemExit(1)\n", tmp_path)
    assert status == compat.FAIL and "SystemExit" in detail


def test_render():
    text = compat.render(
        [compat.Result("o/r", "a.py", compat.OK, "commands: 1"), compat.Result("o/r", "b.py", compat.FAIL, "x | y")]
    )
    assert "**1** of 2 (50%)" in text and "x \\| y" in text


def test_render_escapes_third_party_text_and_has_russian():
    results = [compat.Result("o/r", "a`<b>.py", compat.FAIL, "<script>alert(1)</script>\nnext")]
    text = compat.render(results)
    assert "<script>" not in text and "&lt;script&gt;alert(1)&lt;/script&gt; next" in text
    assert "`a'&lt;b&gt;.py`" in text
    ru = compat.render(results, "ru")
    assert ru.startswith("# Совместимость с модулями Hikka/FTG") and "загружается: **0** из 1 (0%)" in ru


def test_prepare_uses_pinned_revision_and_checks_blob(tmp_path, monkeypatch):
    repo, pin = next(iter(compat.read_lock().items()))
    content = DEMO.encode("utf-8")
    blob_data = f"blob {len(content)}\0".encode() + content
    blob = hashlib.sha1(blob_data, usedforsecurity=False).hexdigest()
    requests = []

    def fetch(url, limit):
        requests.append(url)
        if "api.github.com" in url:
            return json.dumps([{"type": "file", "name": "test.py", "sha": blob}]).encode()
        return content

    monkeypatch.setattr(compat, "_get", fetch)
    snapshot = tmp_path / "snapshot"
    compat.prepare(snapshot, [repo], 1)
    assert requests == [
        f"https://api.github.com/repos/{repo}/contents/?ref={pin}",
        f"https://raw.githubusercontent.com/{repo}/{pin}/test.py",
    ]
    (entry,) = compat.read_inputs(snapshot / "inputs.json")
    assert entry.sha256 == hashlib.sha256(content).hexdigest()
    assert (snapshot / "0000.py").read_bytes() == content
    content = b"different file"
    with pytest.raises(ValueError, match="Git blob mismatch"):
        compat.prepare(tmp_path / "invalid", [repo], 1)


def test_report_cannot_change_module_identity_or_inject_markup(tmp_path):
    repo, pin = next(iter(compat.read_lock().items()))
    entry = compat.Input(repo, pin, "test.py", "a" * 64)
    inputs, report = tmp_path / "inputs.json", tmp_path / "report.json"
    compat._write_records(inputs, [entry])

    def write(rows):
        report.write_text(json.dumps({"schema": 1, "modules": rows}), "utf-8")

    result = {**asdict(entry), "status": compat.FAIL, "detail": "[unsafe link](https://example.org)"}
    write([result])
    assert "[unsafe link](" not in compat.render(compat.read_report(inputs, report))
    write([{**result, "sha256": "b" * 64}])
    with pytest.raises(ValueError, match="input snapshot"):
        compat.read_report(inputs, report)
    write([{**result, "detail": "two\nlines"}])
    with pytest.raises(ValueError, match="verdict"):
        compat.read_report(inputs, report)


def test_container_output_is_bounded_and_timed_out_containers_are_removed(tmp_path, monkeypatch):
    async def scenario():
        stream = asyncio.StreamReader()
        stream.feed_data(b"x" * (compat.MAX_OUTPUT + 1))
        assert await compat._read_verdict(SimpleNamespace(stdout=stream)) == (
            compat.FAIL,
            "worker output exceeded limit",
        )

        class HungProcess:
            returncode = None
            stdout = asyncio.StreamReader()

            def kill(self):
                self.returncode = -9
                self.stdout.feed_eof()

            async def wait(self):
                return self.returncode

        process = HungProcess()
        commands = []

        async def removed():
            return 0

        async def start(*command, **kwargs):
            assert "GITHUB_TOKEN" not in kwargs["env"]
            commands.append(command)
            if command[1] == "rm":
                return SimpleNamespace(wait=removed)
            assert kwargs["stdin"].read() == b"pass\n"
            return process

        monkeypatch.setenv("GITHUB_TOKEN", "unused")
        monkeypatch.setattr(compat.asyncio, "create_subprocess_exec", start)
        monkeypatch.setattr(compat, "CONTAINER_TIMEOUT", 0.01)
        path = tmp_path / "0000.py"
        path.write_bytes(b"pass\n")
        entry = compat.Input("o/r", "a" * 40, "test.py", hashlib.sha256(path.read_bytes()).hexdigest())
        result = await compat._container(path, entry, "compat:local", ["docker"])
        assert result == (compat.FAIL, "worker exceeded wall-clock limit")
        assert commands[0][commands[0].index("--network") + 1] == "none"
        assert process.returncode == -9 and commands[1] == ("docker", "rm", "-fv", commands[0][3])

    asyncio.run(scenario())
