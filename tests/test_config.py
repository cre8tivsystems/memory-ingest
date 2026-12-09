import pytest

from memory_ingest.config import load_settings


def test_file_then_environment_precedence(tmp_path, monkeypatch):
    cfg = tmp_path / "c.toml"
    cfg.write_text('db = "x.db"\n[llm]\nbase_url = "http://file/v1"\nmodel = "m1"\n'
                   '[extraction]\nsubject = "Alex"\ndate_prefix = false\n'
                   '[destination]\ndedupe_threshold = 0.9\n')
    monkeypatch.setenv("LLM_MODEL", "m2")
    monkeypatch.setenv("MCP_MEMORY_API_KEY", "k1")
    monkeypatch.setenv("MEMORY_API_KEY", "k2")
    s = load_settings(str(cfg))
    assert s.db == "x.db"
    assert s.llm.base_url == "http://file/v1" and s.llm.model == "m2"
    assert s.extraction.subject == "Alex" and s.extraction.date_prefix is False
    assert s.destination.dedupe_threshold == 0.9
    assert s.destination.api_key == "k2"


def test_unknown_setting_is_an_error(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[llm]\nbase_ur = 'typo'\n")
    with pytest.raises(ValueError, match="base_ur"):
        load_settings(str(cfg))


def test_missing_explicit_config_is_an_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_settings(str(tmp_path / "nope.toml"))
