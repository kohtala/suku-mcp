# suku-mcp

This project implements a Model Context Protocol (MCP) server for working with various Finnish genealogy digital archives, reading the handwritten pages and caching the transcriptions.

## Installation

Use `uv tool install` to install `suku-mcp` into a persistent, isolated environment. This is preferred over `uvx` because startup is fast without re-resolving packages and optional HTR/CUDA extras are preserved.

### From Git remote

```powershell
# Base install (SSHY, HisKi, Astia, Riksarkivet)
uv tool install git+https://github.com/kohtala/suku-mcp.git

# With single-line HTR (CPU)
uv tool install "suku-mcp[htr] @ git+https://github.com/kohtala/suku-mcp.git"

# With single-line HTR (CUDA 13.4)
uv tool install "suku-mcp[htr-cu134] @ git+https://github.com/kohtala/suku-mcp.git"
```

### Editable install from a local clone

Use `--editable` when actively developing `suku-mcp`:

```powershell
# Base install
uv tool install --editable C:\path\to\suku-mcp

# With single-line HTR (CPU)
uv tool install --editable "C:\path\to\suku-mcp[htr]"

# With single-line HTR (CUDA 13.4)
uv tool install --editable "C:\path\to\suku-mcp[htr-cu134]"
```

### PATH setup

Make sure `uv`'s tool bin directory is on your `PATH`, then restart VS Code / Antigravity:

```powershell
uv tool update-shell
```

Verify the executable is discoverable:

```powershell
# Windows
where.exe suku-mcp

# Linux / macOS
which suku-mcp
```

## Upgrading & Reloading

Upgrade a non-editable or Git install with:

```powershell
uv tool upgrade suku-mcp
```

If dependencies or extras change, re-run `uv tool install --reinstall ...` with the desired extras.

On Windows, reload the VS Code window (`Developer: Reload Window`) or restart MCP servers after upgrading or editing an editable install so the running `suku-mcp.exe` releases its file lock and picks up the changes.

## Configuration with research repository

This repository is also an Antigravity plugin (`plugin.json` and `mcp_config.json` at the repo root) bundling the MCP servers (`suku-mcp`, `kansallisarkisto`, and `ra-mcp`) and on-demand skills (`skills/genealogy-research/` and `skills/astia-tuomiokirjat/`).

Install it globally via the Antigravity CLI:

```powershell
# From Git remote
agy plugin install https://github.com/kohtala/suku-mcp

# Or from a local clone
agy plugin install C:\path\to\suku-mcp
```

Or register a local checkout directly in `~/.gemini/config/plugins.json` (`%USERPROFILE%\.gemini\config\plugins.json` on Windows) so edits take effect live without copying:

```json
{
  "entries": [
    {
      "path": "~/Documents",
      "include_only": ["suku-mcp"]
    }
  ]
}
```

The plugin declares `SUKU_ANALYSES_DIR` as a setup variable in Antigravity: when enabling `suku-genealogy` on the plugin's settings page, set it to the path of your Git-tracked `analyses/` directory. The value is saved in your user-level Antigravity config (`~/.gemini/config/config.json` / `%USERPROFILE%\.gemini\config\config.json`), outside Git.

For VS Code, if you keep the `analyses/` directory with the research files, add `.vscode/mcp.json`:

```json
{
  "servers": {
    "suku-mcp": {
      "command": "suku-mcp",
      "env": {
        "SUKU_ANALYSES_DIR": "${workspaceFolder}/analyses"
      }
    }
  }
}
```

### Environment variables & credentials

- **`SUKU_ANALYSES_DIR`** *(optional)* — Store of page analyses. Resolution order:
  1. Explicit `SUKU_ANALYSES_DIR` environment variable override.
  2. User-data fallback: `$XDG_DATA_HOME/suku-mcp/analyses`, `%LOCALAPPDATA%\suku-mcp\analyses` on Windows, or `~/.local/share/suku-mcp/analyses`.
- **`SUKU_CACHE_DIR`** *(optional)* — Defaults to `~/.cache/suku-mcp` for the ephemeral HTTP/image SQLite cache (`cache.db`).
- **SSHY credentials** — Store credentials in `~/.netrc` (`%USERPROFILE%\.netrc` on Windows) or in `SSHY_USER` / `SSHY_PASS` environment variables. Never commit credentials to tracked files or MCP configs.



## Portability & Credentials

- Keep tracked MCP configurations portable across Windows, Linux, and arbitrary checkout paths: invoke the installed `suku-mcp` command directly and pass `SUKU_ANALYSES_DIR` via `${workspaceFolder}` where needed, with no hardcoded local paths.
- Never store SSHY credentials in tracked files or MCP configs; rely on `~/.netrc` (`%USERPROFILE%\.netrc` on Windows) or environment variables.

## Verification

After installing and reloading the window / restarting MCP servers, run `search_analyses` and verify the returned `analyses_dir` points to this repository's `analyses/` directory.
