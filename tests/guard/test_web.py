"""The web guard: pages that show a secret, MCP tools that return one, tab state, page script, and the redaction of
what an MCP call hands back. Every URL, path and secret here is synthetic."""

import json

import pytest

from shapa import policypacks as packs
from shapa.guard import engine, event as ev, hook, web
from tests.guard.packset import name_private_pack

TABS = "mcp__claude-in-chrome__"
SECRET_TAB_URL = "https://supabase.com/dashboard/project/abcxyz/settings/api"


@pytest.fixture
def world(tmp_path, guard_world, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("SHAPA_GUARD_STATE", str(state))
    monkeypatch.chdir(root)
    return {**guard_world, "root": root, "state": state}


def call(world, tool, tool_input, harness="claude", session="s1"):
    payload = {"tool_name": tool, "tool_input": tool_input, "cwd": str(world["root"]), "session_id": session}
    return engine.decide(ev.normalize(harness, payload))


def post(world, tool, tool_input, response, session="s1", harness="claude"):
    payload = {"tool_name": tool, "tool_input": tool_input, "tool_response": response, "session_id": session}
    return web.post(harness, payload, packs.load_default().tables, roots=[str(world["root"])])


def navigate(world, tab, url, response=None, tool=TABS + "navigate"):
    return post(world, tool, {"tabId": tab, "url": url}, response if response is not None else {"ok": True})


@pytest.mark.parametrize("url", [
    "https://supabase.com/dashboard/project/abcxyz/settings/database",
    "https://supabase.com/dashboard/project/abcxyz/settings/api-keys",
    "https://SUPABASE.COM/dashboard/project/abcxyz/SETTINGS/API",
    "https://supabase.com/dashboard/project/abcxyz/settings/database/",
    "https://supabase.com/dashboard/project/abcxyz/settings/database?tab=connection",
    "https://supabase.com/dashboard/project/abcxyz/auth/providers",
    "https://supabase.com/dashboard/project/abcxyz/sql/new",
    "https://supabase.com/dashboard/project/abcxyz?showConnect=true",
    "https://vercel.com/my-team/my-app/settings/environment-variables",
    "https://vercel.com/account/tokens",
    "https://github.com/my-org/my-repo/settings/secrets/actions",
    "https://github.com/settings/tokens",
    "https://github.com/settings/personal-access-tokens/new",
    "https://dashboard.stripe.com/test/apikeys",
    "https://console.anthropic.com/settings/keys",
    "https://platform.openai.com/api-keys",
    "https://console.cloud.google.com/apis/credentials?project=x",
    "https://console.aws.amazon.com/iam/home?region=us-east-1#/security_credentials",
    "https://dash.cloudflare.com/abc123/api-tokens",
    "https://dashboard.clerk.com/apps/foo/api-keys",
    "https://console.twilio.com/",
    "https://resend.com/api-keys",
    "https://console.upstash.com/redis/abc123",
    "https://example.com/some/path/credentials/view",
    "https://example.com/oauth/clients/42",
    "https://example.com/app?tab=api-keys",
    "https://example.com/app#environment-variables",
])
def test_a_secret_page_is_a_secret_url(url):
    assert web.is_secret_url(url, web.Rules(packs.load_default().tables)), url


@pytest.mark.parametrize("url", [
    "https://supabase.com/dashboard/project/abcxyz", "https://supabase.com/docs/guides/database",
    "https://github.com/my-org/my-repo/issues/1", "https://vercel.com/my-team/my-app", "https://example.com/",
    "https://example.com/pricing", "",
])
def test_an_ordinary_page_is_not(url):
    assert not web.is_secret_url(url, web.Rules(packs.load_default().tables)), url


@pytest.mark.parametrize("url", [
    "https://supabase.com/dashboard/project/abcxyz/settings/%61pi",
    "https://supabase.com/dashboard/project/abcxyz/settings/%2561pi",
    "https://supabase.com./dashboard/project/abcxyz/settings/api",
    "https://supabase.com:443/dashboard/project/abcxyz/settings/api",
    "https://supabase.com\\dashboard\\project\\abcxyz\\settings\\api",
    "https://supabase.com/dashboard/project/abcxyz/set\ttings/api",
    "https://supabase.com/dashboard/project/abcxyz/settings/a\npi",
    "https://github.com\\settings\\tokens",
    "https://github.com:443/settings/profile",
])
def test_the_spellings_a_browser_reads_as_the_same_page_are_refused(url):
    assert web.is_secret_url(url, web.Rules(packs.load_default().tables)), url


def test_a_settings_root_is_refused_whole_even_when_no_keyword_names_it():
    rules = web.Rules(packs.load_default().tables)
    assert web.is_secret_url("https://vercel.com/my-team/my-app/settings/domains", rules)
    assert web.is_secret_url("https://github.com/my-org/my-repo/settings", rules)


def private_pack(world, monkeypatch, body):
    directory = world["home"] / "private-packs"
    directory.mkdir()
    pack = directory / "web_private.toml"
    name_private_pack(world, "web_private")
    pack.write_text(body)
    pack.chmod(0o600)
    monkeypatch.setenv("SHAPA_GUARD_PACKS", str(directory))


PRIVATE = """
[pack]
name = "web_private"
version = 1

[tables.web_private]
secret_pages = ['example-host\\.test/console/keys']
settings_roots = [{ pattern = 'example-host\\.test/settings(/|$)', safe_subpaths = ['settings/profile'] }]
deny_servers = ["example-host"]

[tables.web_private.safe_tools]
example-host = ["list_things"]
"""


def test_a_private_pack_adds_its_own_providers_and_safe_subpaths(world, monkeypatch):
    private_pack(world, monkeypatch, PRIVATE)
    rules = web.Rules(packs.load_default().tables)
    assert web.is_secret_url("https://example-host.test/console/keys", rules)
    assert web.is_secret_url("https://example-host.test/settings/billing", rules)
    assert not web.is_secret_url("https://example-host.test/settings/profile", rules)
    assert call(world, "mcp__example-host__get_thing", {}).verdict == ev.DENY
    assert call(world, "mcp__example-host__list_things", {}).verdict == ev.ALLOW
    assert call(world, "WebFetch", {"url": "https://example-host.test/console/keys"}).verdict == ev.DENY
    assert call(world, "WebFetch", {"url": "https://example.com/"}).verdict == ev.ALLOW


def test_a_malformed_web_table_is_a_pack_error():
    with pytest.raises(packs.PackError):
        web.Rules({"web_bad": {"secret_pages": ["("]}})
    with pytest.raises(packs.PackError):
        web.Rules({"web_bad": {"surprise": []}})
    with pytest.raises(packs.PackError):
        web.Rules({"other": {}})


def test_a_pack_with_a_broken_web_table_denies_everything(world, monkeypatch):
    private_pack(world, monkeypatch, PRIVATE.replace("example-host\\.test/console/keys", "("))
    decision = call(world, "WebFetch", {"url": "https://example.com/"})
    assert decision.verdict == ev.DENY


@pytest.mark.parametrize("tool", [
    "mcp__vercel__get_project_env", "mcp__vercel__filter_project_envs", "mcp__vercel__get_auth_token",
    "mcp__vercel__create_api_keys", "mcp__supabase__get_secret_key", "mcp__github__get_pat_token",
    "mcp__anything__decrypt_blob", "mcp__anything__read_credential", "mcp__anything__fetch_signing_key",
    "mcp__neon__get_connection_uri", "mcp__firecrawl__rotate_key", "mcp__github__create_issue",
])
def test_an_mcp_tool_that_returns_a_secret_is_denied(world, tool):
    assert call(world, tool, {}).verdict == ev.DENY


@pytest.mark.parametrize("tool", [
    "mcp__vercel__list_projects", "mcp__github__search_repositories", "mcp__memory__create_entities",
    "mcp__tracker__create_issue",
])
def test_an_ordinary_mcp_tool_is_allowed(world, tool):
    assert call(world, tool, {}).verdict == ev.ALLOW


def test_a_provider_server_denies_every_tool_that_is_not_on_its_short_list(world):
    assert call(world, "mcp__supabase__list_tables", {}).verdict == ev.ALLOW
    assert call(world, "mcp__supabase__run_something_new", {}).verdict == ev.DENY
    assert call(world, "mcp__Supabase__run_something_new", {}).verdict == ev.DENY


def test_the_server_is_read_from_every_harness_spelling(world):
    assert call(world, "mcp_supabase_run_something_new", {}, harness="gemini").verdict == ev.DENY
    assert call(world, "mcp__supabase__run_something_new", {}, harness="codex").verdict == ev.DENY
    assert web.split_mcp("opencode", "mcp_vercel_get_project_env") == ("vercel", "get_project_env")
    assert web.split_mcp("claude", "Bash") == (None, "Bash")


def test_a_fetch_is_refused_on_a_secret_page_only(world):
    assert call(world, "WebFetch", {"url": SECRET_TAB_URL, "prompt": "show"}).verdict == ev.DENY
    assert call(world, "WebFetch", {"url": "https://example.com/docs", "prompt": "show"}).verdict == ev.ALLOW
    assert call(world, "WebSearch", {"query": "supabase api keys"}).verdict == ev.ALLOW


def test_navigation_is_refused_on_a_secret_page_whatever_the_server_is_called(world):
    for tool in (TABS + "navigate", "mcp__some-other-browser__goto", "mcp__x__open_url", TABS + "tabs_create_mcp"):
        assert call(world, tool, {"url": SECRET_TAB_URL, "tabId": 1}).verdict == ev.DENY, tool
        assert call(world, tool, {"url": "https://example.com/", "tabId": 1}).verdict == ev.ALLOW, tool


def test_tab_listing_creating_and_closing_are_always_allowed(world):
    for tool in (TABS + "tabs_context_mcp", TABS + "tabs_close_mcp", TABS + "tabs_create_mcp"):
        assert call(world, tool, {}).verdict == ev.ALLOW, tool


def test_an_observe_tool_on_an_unknown_tab_is_refused_until_the_tab_is_navigated(world):
    for tool in (TABS + "get_page_text", TABS + "read_page", TABS + "computer", TABS + "find"):
        assert call(world, tool, {"tabId": 4}).verdict == ev.DENY, tool
        assert call(world, tool, {}).verdict == ev.DENY, tool
    navigate(world, 4, "https://example.com/")
    assert call(world, TABS + "get_page_text", {"tabId": 4}).verdict == ev.ALLOW
    assert call(world, TABS + "get_page_text", {"tabId": "4"}).verdict == ev.ALLOW
    assert call(world, TABS + "get_page_text", {"tabId": 4}, session="other").verdict == ev.DENY


def test_an_observe_tool_on_a_secret_tab_is_refused(world):
    navigate(world, 6, SECRET_TAB_URL)
    for tool in (TABS + "get_page_text", TABS + "read_page", TABS + "javascript_tool", TABS + "computer"):
        assert call(world, tool, {"tabId": 6, "text": "1", "action": "screenshot"}).verdict == ev.DENY, tool


def test_the_state_comes_from_a_structured_tool_result_too(world):
    post(world, TABS + "navigate", {"url": "https://example.com/"}, {"tabs": [
        {"id": 5, "url": "https://example.com/landing"}, {"tabId": 6, "url": SECRET_TAB_URL}]})
    assert call(world, TABS + "get_page_text", {"tabId": 5}).verdict == ev.ALLOW
    assert call(world, TABS + "get_page_text", {"tabId": 6}).verdict == ev.DENY


def test_the_landed_url_of_a_redirect_replaces_the_one_asked_for(world):
    navigate(world, 7, "https://example.com/go", {"url": SECRET_TAB_URL})
    assert call(world, TABS + "get_page_text", {"tabId": 7}).verdict == ev.DENY


def test_back_and_forward_drop_the_state_instead_of_keeping_a_stale_page(world):
    navigate(world, 8, "https://example.com/")
    assert call(world, TABS + "get_page_text", {"tabId": 8}).verdict == ev.ALLOW
    navigate(world, 8, "back")
    assert call(world, TABS + "get_page_text", {"tabId": 8}).verdict == ev.DENY
    assert call(world, TABS + "navigate", {"tabId": 8, "url": "back"}).verdict == ev.ALLOW


def test_a_script_or_click_that_may_leave_the_page_makes_the_tab_unknown(world):
    for tool, tool_input in ((TABS + "javascript_tool", {"tabId": 9, "text": "location.href = '/x'"}),
                             (TABS + "javascript_tool", {"tabId": 9, "text": "location = '/x'"}),
                             (TABS + "javascript_tool", {"tabId": 9, "text": "document.forms[0].submit()"}),
                             (TABS + "computer", {"tabId": 9, "action": "left_click"})):
        navigate(world, 9, "https://example.com/")
        assert call(world, TABS + "get_page_text", {"tabId": 9}).verdict == ev.ALLOW
        post(world, tool, tool_input, {"ok": True})
        assert call(world, TABS + "get_page_text", {"tabId": 9}).verdict == ev.DENY, tool_input


@pytest.mark.parametrize("code", [
    "document.cookie", "window.localStorage.getItem('token')", "sessionStorage.getItem('x')",
    "navigator.clipboard.readText()", "document.querySelector('input[type=\"password\"]').value",
    "document.querySelector(\"input[type='password']\").value", "document['cookie']", 'document["cookie"]',
    "navigator['clipboard'].readText()", "const c = document; c.cookie", "eval('doc'+'ument.coo'+'kie')",
    "document.getElementById(String.fromCharCode(112,119)).value",
    "Object.getOwnPropertyDescriptor(Document.prototype,'cookie').get.call(document)",
    "new Function('return doc'+'ument.coo'+'kie')()",
])
def test_page_script_that_reads_credentials_is_refused_on_any_page_and_under_any_server_name(world, code):
    navigate(world, 1, "https://example.com/")
    for tool in (TABS + "javascript_tool", "mcp__renamed-server__javascript_tool", "mcp__chrome-devtools__evaluate_script"):
        assert call(world, tool, {"tabId": 1, "text": code, "function": code}).verdict == ev.DENY, (tool, code)


def test_harmless_page_script_is_allowed_on_a_known_tab(world):
    navigate(world, 1, "https://example.com/")
    assert call(world, TABS + "javascript_tool", {"tabId": 1, "action": "javascript_exec", "text": "document.title"}).verdict == ev.ALLOW


def test_the_tab_state_holds_a_classification_and_never_a_url(world):
    navigate(world, 3, "https://example.com/private-path?token=SHOULD_NEVER_BE_STORED")
    navigate(world, 4, SECRET_TAB_URL + "?apikey=SHOULD_NEVER_BE_STORED")
    kept = "".join(path.read_text() for path in world["state"].iterdir())
    assert "SHOULD_NEVER_BE_STORED" not in kept and "example.com" not in kept and "supabase" not in kept
    tabs = json.loads((world["state"] / "web-tabs.json").read_text())
    assert tabs["s1:3"]["known"] and not tabs["s1:3"]["secret"]
    assert tabs["s1:4"]["secret"]
    assert set(tabs["s1:3"]) == {"known", "secret", "host_hash", "updated_at"}
    assert oct((world["state"] / "web-tabs.json").stat().st_mode & 0o777) == "0o600"


def test_the_host_hash_is_salted_and_tells_two_hosts_apart(world):
    first = web.host_hash("https://one.example/")
    assert first == web.host_hash("https://ONE.example:443/x") and first != web.host_hash("https://two.example/")
    assert "one.example" not in first and web.host_hash("back") is None


def test_a_tab_state_file_that_is_corrupt_or_old_is_ignored(world):
    world["state"].mkdir(parents=True)
    (world["state"] / "web-tabs.json").write_text("{not json")
    assert web.load_tabs() == {}
    (world["state"] / "web-tabs.json").write_text(json.dumps({"s:1": {"known": True, "secret": False, "updated_at": 1}}))
    assert web.load_tabs() == {}
    assert call(world, TABS + "get_page_text", {"tabId": 1}, session="s").verdict == ev.DENY


# -- the isolated browser server ---------------------------------------------------------------------------------------


def test_an_isolated_browser_observes_the_selected_page_without_a_tab_id(world):
    for tool, tool_input in (("mcp__chrome-devtools__take_snapshot", {}), ("mcp__chrome-devtools__list_console_messages", {}),
                             ("mcp__chrome-devtools__take_screenshot", {"filePath": str(world["root"] / "shot.png")})):
        assert call(world, tool, tool_input).verdict == ev.ALLOW, tool


def test_an_isolated_browser_still_refuses_secret_pages_and_credential_scripts(world):
    assert call(world, "mcp__chrome-devtools__navigate_page", {"url": SECRET_TAB_URL}).verdict == ev.DENY
    assert call(world, "mcp__chrome-devtools__new_page", {"url": SECRET_TAB_URL}).verdict == ev.DENY
    assert call(world, "mcp__chrome-devtools__navigate_page", {"url": "https://example.com/"}).verdict == ev.ALLOW
    assert call(world, "mcp__chrome-devtools__evaluate_script", {"function": "() => document.cookie"}).verdict == ev.DENY
    assert call(world, "mcp__chrome-devtools__evaluate_script", {"function": "() => document.title"}).verdict == ev.ALLOW


def test_an_isolated_browser_refuses_local_pages_and_scripts_loaded_from_a_file(world):
    for url in ("file:///etc/hosts", " FILE:///x", "view-source:file:///x"):
        assert call(world, "mcp__chrome-devtools__navigate_page", {"url": url}).verdict == ev.DENY, url
    assert call(world, "mcp__chrome-devtools__evaluate_script", {"sourcePath": "x.js"}).verdict == ev.DENY


def test_an_isolated_browser_names_files_only_inside_the_workspace(world):
    inside = str(world["root"] / "shot.png")
    assert call(world, "mcp__chrome-devtools__take_screenshot", {"filePath": inside}).verdict == ev.ALLOW
    assert call(world, "mcp__chrome-devtools__upload_file", {"filePath": "../outside.txt", "uid": "1"}).verdict == ev.DENY
    assert call(world, "mcp__chrome-devtools__upload_file", {"filePath": "/etc/passwd", "uid": "1"}).verdict == ev.DENY
    secret = world["root"] / ".env"
    secret.write_text("K=v")
    assert call(world, "mcp__chrome-devtools__upload_file", {"filePath": str(secret), "uid": "1"}).verdict == ev.DENY
    (world["root"] / "link").symlink_to("/etc/passwd")
    assert call(world, "mcp__chrome-devtools__upload_file", {"filePath": str(world["root"] / "link"), "uid": "1"}).verdict == ev.DENY


def test_a_file_argument_of_any_mcp_tool_is_checked_like_a_read(world):
    assert call(world, "mcp__files__read", {"path": "/proc/self/environ"}).verdict == ev.DENY
    assert call(world, "mcp__files__read", {"path": str(world["root"] / ".env")}).verdict == ev.DENY


# -- after the call ------------------------------------------------------------------------------------------------------


def test_an_env_file_value_is_masked_in_a_tool_result_in_every_encoding(world):
    (world["root"] / ".env").write_text("DATABASE_URL=postgres://u:abcdef123456@db.example/x\nSAMPLE_TOKEN='s3cr3t-value-123'\n")
    import base64
    from urllib.parse import quote
    value = "s3cr3t-value-123"
    response = [{"type": "text", "text": f"plain {value} quoted {quote(value, safe='')} b64 {base64.b64encode(value.encode()).decode()} "
                                          f"hex {value.encode().hex()} url postgres://u:abcdef123456@db.example/x"}]
    out = post(world, "mcp__files__read", {}, response)
    text = out["hookSpecificOutput"]["updatedMCPToolOutput"][0]["text"]
    assert "s3cr3t" not in text and "abcdef123456" not in text and value.encode().hex() not in text
    assert out["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert out["hookSpecificOutput"]["updatedToolOutput"] == out["hookSpecificOutput"]["updatedMCPToolOutput"]


def test_an_environment_variable_with_a_secret_name_is_masked_but_a_path_or_short_value_is_not(world, monkeypatch):
    monkeypatch.setenv("PROVIDER_API_TOKEN", "tok-from-the-environment-9")
    monkeypatch.setenv("SOME_SECRET_DIR", "/var/lib/thing")
    monkeypatch.setenv("TINY_TOKEN", "abc")
    out = post(world, "mcp__x__read", {}, "a tok-from-the-environment-9 b /var/lib/thing c abc")
    assert out["hookSpecificOutput"]["updatedMCPToolOutput"] == f"a {web.ENV_MASK} b /var/lib/thing c abc"


def test_a_secret_split_across_two_text_blocks_is_still_masked(world):
    (world["root"] / ".env").write_text("A_KEY=split-secret-value-77\n")
    out = post(world, "mcp__x__read", {}, [{"type": "text", "text": "line split-secret"}, {"type": "text", "text": "-value-77 end"}])
    joined = "".join(block["text"] for block in out["hookSpecificOutput"]["updatedMCPToolOutput"])
    assert "split-secret" not in joined and "value-77" not in joined


def test_a_secret_shaped_token_is_masked_even_with_no_env_file(world):
    out = post(world, "mcp__x__read", {}, {"content": [{"type": "text", "text": "key sk-ant-api03-" + "A" * 40}]})
    assert "sk-ant-api03-" + "A" * 40 not in json.dumps(out)


def test_a_clean_result_is_left_alone(world):
    assert post(world, "mcp__x__read", {}, {"content": [{"type": "text", "text": "nothing to see"}]}) is None
    assert post(world, "mcp__x__read", {}, None) is None
    assert post(world, "Bash", {}, "ok") is None


def test_only_claude_code_can_have_its_output_replaced(world):
    (world["root"] / ".env").write_text("A_KEY=whatever-secret-99\n")
    assert post(world, "mcp__x__read", {}, "whatever-secret-99", harness="codex") is None
    assert post(world, "mcp__x__read", {}, "whatever-secret-99", harness="gemini") is None


def test_an_image_is_withheld_while_its_tab_is_on_a_secret_page(world):
    navigate(world, 2, SECRET_TAB_URL)
    image = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AAAA"}}
    out = post(world, TABS + "computer", {"tabId": 2, "action": "screenshot"}, [image, {"type": "text", "text": "ok"}])
    body = out["hookSpecificOutput"]["updatedMCPToolOutput"]
    assert body[0] == {"type": "text", "text": web.IMAGE_NOTICE} and body[1]["text"] == "ok"
    navigate(world, 3, "https://example.com/")
    assert post(world, TABS + "computer", {"tabId": 3, "action": "screenshot"}, [image]) is None


def test_an_image_with_no_tab_is_withheld_when_any_tab_of_the_session_is_secret(world):
    navigate(world, 2, SECRET_TAB_URL)
    image = {"type": "image", "mimeType": "image/png", "data": "AAAA"}
    out = post(world, "mcp__chrome-devtools__take_screenshot", {}, [image])
    assert out["hookSpecificOutput"]["updatedMCPToolOutput"] == [{"type": "text", "text": web.IMAGE_NOTICE}]


def test_a_failure_while_redacting_withholds_the_output(world, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("synthetic")
    monkeypatch.setattr(web, "redact_node", boom)
    out = post(world, "mcp__x__read", {}, "anything")
    assert out == web.withheld() and web.WITHHELD_NOTICE in json.dumps(out)


# -- the hook ----------------------------------------------------------------------------------------------------------


def test_the_post_hook_prints_the_replacement_body_and_exits_zero(world):
    (world["root"] / ".env").write_text("A_KEY=hook-secret-value-55\n")
    payload = {"tool_name": "mcp__x__read", "tool_input": {}, "tool_response": "has hook-secret-value-55", "session_id": "s1"}
    outcome = hook.run_post("claude", json.dumps(payload))
    assert outcome.code == 0
    assert "hook-secret-value-55" not in outcome.stdout and web.ENV_MASK in outcome.stdout


def test_the_post_hook_is_silent_when_nothing_changes_and_withholds_on_bad_input(world):
    clean = {"tool_name": "mcp__x__read", "tool_input": {}, "tool_response": "fine", "session_id": "s1"}
    assert hook.run_post("claude", json.dumps(clean)) == hook.Outcome(0, "")
    bad = hook.run_post("claude", "{broken")
    assert bad.code == 0 and web.WITHHELD_NOTICE in bad.stdout
    assert hook.run_post("claude", "[1]").stdout == bad.stdout
    assert hook.run_post("codex", "{broken") == hook.Outcome(0, "")


def test_the_post_hook_command_exits_zero_with_the_body_on_stdout_and_refuses_a_bad_harness(world):
    import os
    import subprocess
    import sys
    env = {**os.environ, "SHAPA_GUARD_STATE": str(world["state"])}
    payload = json.dumps({"tool_name": "mcp__x__read", "tool_input": {}, "session_id": "s1",
                          "tool_response": "DB_PASSWORD=supersecretvalue123"})
    run = subprocess.run([sys.executable, "-m", "shapa", "hook", "posttool", "--harness", "claude"], input=payload,
                         capture_output=True, text=True, env=env, cwd=str(world["root"]))
    assert run.returncode == 0 and "supersecretvalue123" not in run.stdout and "[REDACTED]" in run.stdout
    bad = subprocess.run([sys.executable, "-m", "shapa", "hook", "posttool", "--harness", "nope"], input=payload,
                         capture_output=True, text=True, env=env, cwd=str(world["root"]))
    assert bad.returncode == 2 and bad.stdout == ""
    assert hook.run_post("claude", b"x" * (hook.MAX_POST_INPUT + 1)).stdout.find(web.WITHHELD_NOTICE) != -1


def test_a_long_run_of_letters_and_digits_does_not_stall_the_redaction(world):
    import time
    padded = ("a1" * 100_000) + " tail"
    started = time.monotonic()
    out = post(world, "mcp__x__read", {}, [{"type": "text", "text": padded}])
    assert out is None and time.monotonic() - started < 2.0


def test_the_tab_store_is_trimmed_to_its_cap_oldest_first(world):
    tabs = {f"s:{n}": {"known": True, "secret": False, "host_hash": None, "updated_at": 1000 + n} for n in range(web.MAX_TABS + 50)}
    web.save_tabs({k: {**v, "updated_at": __import__("time").time() - (web.MAX_TABS + 50 - n)} for n, (k, v) in enumerate(tabs.items())})
    kept = json.loads((world["state"] / "web-tabs.json").read_text())
    assert len(kept) == web.MAX_TABS and "s:0" not in kept and f"s:{web.MAX_TABS + 49}" in kept
