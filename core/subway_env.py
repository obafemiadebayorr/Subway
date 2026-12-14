"""Environment for provider CLIs that Subway runs headless (continue, new chat, fork/transplant)."""
import os

_EDITOR_VARS = ("CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


def headless_env(base=None):
    """Copy of the environment marked SUBWAY_HEADLESS=1, without the editor identity it may have inherited.

    The HUD is often started from a VS Code terminal, so its env says "claude-vscode". A headless run that
    inherits that looks like an open tab, and the wake hook then holds `claude -p` open waiting for events."""
    env = dict(os.environ if base is None else base)
    for k in list(env):
        if k in _EDITOR_VARS or k.startswith("VSCODE_"):
            env.pop(k, None)
    for k in ("SUBWAY_WORKER", "SUBWAY_WORKER_ID", "SUBWAY_WORKER_SECRET", "SUBWAY_THREAD_KIND"):
        env.pop(k, None)  # a native chat started from inside a worker run is not that worker
    for k in (
        "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_AGENT_ID", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_VSCODE_HOST",
        "ANTIGRAVITY_LS_VERSION", "ANTIGRAVITY_SOURCE_METADATA",
    ):
        env.pop(k, None)  # never attach headless `agy` to an inherited IDE language server
    # Strip dead ephemeral sandbox proxy certs / loopback proxies so a HUD restarted from
    # an agent tool shell never poisons headless CLIs with a torn-down proxy port.
    _cert_keys = (
        "SSL_CERT_FILE", "CURL_CA_BUNDLE", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE",
        "GRPC_DEFAULT_SSL_ROOTS_FILE_PATH", "PIP_CERT", "GIT_SSL_CAINFO",
        "AWS_CA_BUNDLE", "npm_config_cafile",
    )
    if any("proxy_cert_" in str(env.get(k) or "") for k in _cert_keys):
        for k in _cert_keys:
            if "proxy_cert_" in str(env.get(k) or ""):
                env.pop(k, None)
        for k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "all_proxy", "ALL_PROXY"):
            if "127.0.0.1:" in str(env.get(k) or ""):
                env.pop(k, None)
    env["SUBWAY_HEADLESS"] = "1"
    return env
