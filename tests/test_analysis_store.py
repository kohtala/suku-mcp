from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from suku_mcp import analysis_store, server


def _clear_analyses_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("SUKU_ANALYSES_DIR", "SSHY_ANALYSES_DIR", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.delenv(var, raising=False)


def test_resolve_analyses_dir_suku_overrides_cwd_and_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_analyses_env(monkeypatch)
    suku_dir = tmp_path / "suku"
    cwd_dir = tmp_path / "cwd"
    (cwd_dir / "analyses").mkdir(parents=True)
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("SUKU_ANALYSES_DIR", str(suku_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg"))

    assert analysis_store.resolve_analyses_dir() == suku_dir


def test_resolve_analyses_dir_ignores_sshy_env_var(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_analyses_env(monkeypatch)
    empty_cwd = tmp_path / "empty"
    empty_cwd.mkdir()
    xdg_dir = tmp_path / "xdg"
    monkeypatch.chdir(empty_cwd)
    monkeypatch.setenv("SSHY_ANALYSES_DIR", str(tmp_path / "legacy"))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))

    assert analysis_store.resolve_analyses_dir() == xdg_dir / "suku-mcp" / "analyses"


def test_resolve_analyses_dir_ignores_cwd_analyses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_analyses_env(monkeypatch)
    cwd_dir = tmp_path / "repo"
    (cwd_dir / "analyses").mkdir(parents=True)
    xdg_dir = tmp_path / "xdg"
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))

    assert analysis_store.resolve_analyses_dir() == xdg_dir / "suku-mcp" / "analyses"


def test_resolve_analyses_dir_fallbacks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_analyses_env(monkeypatch)
    empty_cwd = tmp_path / "empty"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    xdg_dir = tmp_path / "xdg"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))
    assert analysis_store.resolve_analyses_dir() == xdg_dir / "suku-mcp" / "analyses"

    monkeypatch.delenv("XDG_DATA_HOME")
    local_app = tmp_path / "localappdata"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr(analysis_store.os, "name", "nt")
    assert analysis_store.resolve_analyses_dir() == local_app / "suku-mcp" / "analyses"

    monkeypatch.delenv("LOCALAPPDATA")
    assert analysis_store.resolve_analyses_dir() == fake_home / ".local" / "share" / "suku-mcp" / "analyses"

    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.setattr(analysis_store.os, "name", "posix")
    assert (
        analysis_store._default_user_data_analyses_dir()
        == fake_home / ".local" / "share" / "suku-mcp" / "analyses"
    )


def test_server_tools_hide_ctx_and_analyses_dir_from_input_schema() -> None:
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "search_analyses" in tools
    assert "get_page_info" in tools
    for tool_name in (
        "get_page_analysis",
        "save_page_analysis",
        "get_person_pages",
        "search_analyses",
        "list_analyzed_pages",
        "get_page_info",
    ):
        schema = getattr(tools[tool_name], "input_schema", None) or getattr(
            tools[tool_name], "inputSchema", {}
        )
        props = schema.get("properties", {})
        assert "ctx" not in props, f"ctx leaked into schema for {tool_name}: {props}"
        assert "analyses_dir" not in props, f"analyses_dir leaked into schema for {tool_name}: {props}"
