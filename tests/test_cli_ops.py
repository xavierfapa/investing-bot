import time
from pathlib import Path

import yaml
from typer.testing import CliRunner

from investbot.cli import app
from investbot.ledger import Ledger

EXAMPLE = Path(__file__).parent.parent / "config" / "config.example.yaml"
runner = CliRunner()


def cfg_file(tmp_path) -> str:
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["storage"]["data_dir"] = str(tmp_path / "data")
    p = tmp_path / "config.yaml"
    p.write_text(yaml.safe_dump(data), encoding="utf-8")
    return str(p)


def test_healthcheck_states(tmp_path):
    cfg = cfg_file(tmp_path)
    r = runner.invoke(app, ["healthcheck", "-c", cfg])
    assert r.exit_code == 1 and "no ledger" in r.output

    led = Ledger(tmp_path / "data" / "ledger.sqlite")
    r = runner.invoke(app, ["healthcheck", "-c", cfg])
    assert r.exit_code == 1 and "no heartbeat" in r.output

    led.heartbeat(int(time.time()) - 30, halted=True)
    r = runner.invoke(app, ["healthcheck", "-c", cfg])
    assert r.exit_code == 0 and "HALTED" in r.output

    led.heartbeat(int(time.time()) - 3600)
    r = runner.invoke(app, ["healthcheck", "-c", cfg])
    assert r.exit_code == 1 and "old" in r.output
    led.close()


def test_backup_rotates_and_is_readable(tmp_path):
    cfg = cfg_file(tmp_path)
    led = Ledger(tmp_path / "data" / "ledger.sqlite")
    led.ensure_account(1000, "EUR", 1)
    led.close()
    out = tmp_path / "bk"
    for _ in range(3):
        r = runner.invoke(app, ["backup", "-c", cfg, "--dest", str(out), "--keep", "2"])
        assert r.exit_code == 0, r.output
        time.sleep(1.05)  # distinct timestamps
    files = sorted(out.glob("ledger_*.sqlite"))
    assert len(files) == 2
    assert Ledger(files[-1]).account()["initial_capital"] == 1000


def test_notify_test_requires_secrets(tmp_path, monkeypatch):
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    r = runner.invoke(app, ["notify-test", "-c", cfg_file(tmp_path)])
    assert r.exit_code == 2
