"""Real children started by the production spawn sites observe the secret scrub."""

import asyncio
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from tests.tools._child_env_fixtures import child_env

_TIER1 = ("TELEGRAM_BOT_TOKEN", "GATEWAY_RELAY_SECRET")
_PROVIDER = "OPENAI_API_KEY"


def _plant(monkeypatch):
    for name in (*_TIER1, _PROVIDER):
        monkeypatch.setenv(name, f"fake-{name.lower()}")


def _probe_script(path: Path, out: Path, names) -> Path:
    path.write_text(
        f"#!{sys.executable}\nimport json, os\n"
        f"open({str(out)!r}, 'w').write(json.dumps({{n: os.environ.get(n) for n in {list(names)!r}}}))\n",
        encoding="utf-8")
    path.chmod(0o755)
    return path


def _compute_host_seen(child_env, monkeypatch, names):
    from tui_gateway.host_supervisor import HostSupervisor

    hello = ("import json, os, sys; print(json.dumps({'type': 'hello', 'seen': "
             f"{{n: os.environ.get(n) for n in {names!r}}}}}), flush=True); sys.stdin.readline()")
    sup = HostSupervisor(registry_path=child_env / "host.json", argv=[sys.executable, "-c", hello],
                         cwd=child_env, expected_build_sha="unknown", autostart=False)
    try:
        sup.start()
        return sup._hello["seen"]
    finally:
        sup.shutdown()


def _install_bridge_deps(site, tmp, monkeypatch):
    """Run the production dependency install of a platform's Node bridge."""
    bridge = tmp / "bridge"
    bridge.mkdir()
    (bridge / "package.json").write_text("{}", encoding="utf-8")
    if site == "whatsapp_npm_gateway":
        from gateway.config import PlatformConfig
        from plugins.platforms.whatsapp.adapter import WhatsAppAdapter

        assert WhatsAppAdapter(PlatformConfig())._ensure_bridge_deps(bridge)
    elif site == "whatsapp_npm_cli":
        from hermes_cli.main_platform_setup import _whatsapp_install_bridge

        assert _whatsapp_install_bridge(bridge)
    elif site == "whatsapp_npm_dashboard":
        from hermes_cli.web_routers.messaging import _ensure_whatsapp_bridge_dependencies

        _ensure_whatsapp_bridge_dependencies(bridge)
    else:
        from plugins.platforms.photon import adapter, cli

        for module in (adapter, cli):
            monkeypatch.setattr(module, "_sidecar_dir", lambda: bridge)
        monkeypatch.setattr(cli, "_npm_error_log", lambda: bridge / "npm-error.log")
        if site == "photon_npm_gateway":
            adapter._reinstall_sidecar_deps()
        else:
            assert cli._install_sidecar() == 0


def test_compute_host_is_hermes_and_keeps_its_full_environment(child_env, monkeypatch):
    # It runs agent turns for the dashboard, so it needs what the turn needs: keys set only in the
    # process env (Docker -e, systemd) are not in any .env for it to reload (#65895).
    _plant(monkeypatch)
    names = [*_TIER1, _PROVIDER]
    assert _compute_host_seen(child_env, monkeypatch, names) == {n: f"fake-{n.lower()}" for n in names}


@pytest.mark.platforms("posix")  # the stand-in binaries are shebang scripts
@pytest.mark.parametrize("site", ["lsp_server", "lsp_go_install", "lsp_npm_install", "raft_bridge", "buzz_cli",
                                  "whatsapp_npm_gateway", "whatsapp_npm_cli", "whatsapp_npm_dashboard",
                                  "photon_npm_gateway", "photon_npm_cli"])
def test_third_party_children_never_see_hermes_credentials(child_env, monkeypatch, site):
    _plant(monkeypatch)
    # Profile home mode (the container default) re-points HOME; the CLIs whose own logins live
    # under the user's HOME get it back, and so do the bridges' npm installs, which read the proxy,
    # CA and registry from ~/.npmrc. Language servers and their installers follow the terminal.
    monkeypatch.setenv("TERMINAL_HOME_MODE", "profile")
    (child_env / "hermes" / "home").mkdir(parents=True, exist_ok=True)
    out = child_env / "seen.json"
    own = {"lsp_server": "LSP_OWN_SETTING", "lsp_go_install": "GOBIN", "lsp_npm_install": "PATH",
           "raft_bridge": "RAFT_CHANNEL_TOKEN", "buzz_cli": "BUZZ_PRIVATE_KEY"}.get(site, "PATH")
    probe = _probe_script(child_env / "probe", out, [*_TIER1, _PROVIDER, own, "HOME"])

    if site == "lsp_server":
        from agent.lsp.client import LSPClient

        async def _run():
            client = LSPClient(server_id="probe", workspace_root=str(child_env), command=[str(probe)],
                               env={"LSP_OWN_SETTING": "kept"})
            await client._spawn()
            await client._proc.wait()
            for task in (client._reader_task, client._stderr_task):
                task.cancel()
        asyncio.run(_run())
    elif site == "lsp_go_install":
        from agent.lsp import install

        with patch.object(install.shutil, "which", return_value=str(probe)):
            install._install_go("example.com/probe@latest", "probe")
    elif site == "lsp_npm_install":
        from agent.lsp import install

        with patch("pm.npm_command", side_effect=lambda env: (str(probe), env)):
            install._install_npm("probe-language-server", "probe")
    elif "_npm_" in site:
        with patch("pm.npm_command", side_effect=lambda env=None, **_kwargs: (str(probe), env or dict(os.environ))):
            _install_bridge_deps(site, child_env, monkeypatch)
    elif site == "buzz_cli":
        from plugins.platforms.buzz.adapter import _exec_buzz

        asyncio.run(_exec_buzz(str(probe), [], relay_url="wss://relay.invalid", private_key="buzz-own"))
    else:
        from gateway.config import PlatformConfig
        from plugins.platforms.raft.adapter import RaftAdapter

        monkeypatch.setenv("RAFT_PROFILE", "probe")
        config = PlatformConfig(enabled=True, extra={"bridge_token": "bridge-own", "runtime_session": "default", "port": 0})
        adapter = RaftAdapter(config)
        with patch("plugins.platforms.raft.adapter.shutil.which", return_value=str(probe)):
            adapter._spawn_bridge(4321)
        adapter._bridge_process.wait(timeout=30)

    seen = json.loads(out.read_text(encoding="utf-8-sig"))
    assert {k: seen[k] for k in (*_TIER1, _PROVIDER)} == dict.fromkeys((*_TIER1, _PROVIDER))
    assert seen[own]  # the child's own configuration still arrives
    user_home = site in ("raft_bridge", "buzz_cli") or site.startswith(("whatsapp_npm_", "photon_npm_"))
    assert seen["HOME"] == str(child_env if user_home else child_env / "hermes" / "home")
