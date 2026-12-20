"""The session reader only accepts current logs."""

import json

import pytest

import paths as zero_paths
import settings
from components.model import servers
from core import timeline
from sessions.entries import build_record, to_line
from sessions.log import Log


@pytest.mark.parametrize("version", range(2, timeline.LOG_FORMAT))
def test_retired_efforts_and_log_formats_cannot_be_replayed_or_appended(tmp_path, version):
    log = Log(tmp_path / "old.jsonl")
    line = to_line(build_record(1, "session", fields={
        "model": "scripted", "mode": "full", "legacy_efforts": True,
        "settings": {"thinking_effort": "model_default"},
    }))
    line["format"] = version
    before = (json.dumps(line) + "\n").encode()
    log.path.write_bytes(before)
    for operation in (log.records, log.branch, lambda: log.append("user", text="later", source="cli")):
        with pytest.raises(timeline.OldLog):
            operation()
        assert log.path.read_bytes() == before


def test_legacy_config_and_models_read_without_rewriting(paths):
    config = zero_paths.config_file()
    config.write_text('effort = "model_default"\njudge_thinking_effort = "max"\n')
    models = zero_paths.models_file()
    models.write_text(
        '[fixture]\nurl = "http://model.invalid/v1"\ncontext_window = 32768\n'
        'max_reasoning_effort = "xhigh"\nchat_tool_efforts = ["model_default", "off"]\n',
    )
    before = [file.read_bytes() for file in (config, models)]
    values = settings.load(config)
    assert values["thinking_effort"] == "default"
    assert "judge_thinking_effort" not in values
    result = servers.load(models, "models.toml")
    assert result["fixture"]["chat_tool_efforts"] == ["default", "off"]
    assert "max_reasoning_effort" not in result["fixture"]
    assert [file.read_bytes() for file in (config, models)] == before
