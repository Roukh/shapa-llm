"""Web and browser tools: what a call may fetch or read before it runs, and what a result may show after.

Before the call (``analyze`` for web tools, ``analyze_mcp`` for MCP tools) this reports ``web.refused`` facts:

* a fetch or navigation to a page that shows a secret (a provider's key, token, variable or settings page; the
  URL is normalized first: percent-decoding, a root dot, a port, backslashes, tab and newline, query keys and
  fragment as path segments);
* an MCP tool that returns secrets outright (an exact list, a keyword in its name, or any tool of a provider's
  server that is not on that server's short list of known read-only tools);
* a read or observe tool (page text, a snapshot, a script, a screenshot, network and console logs, an upload) on a tab
  whose last known page is a secret page or is unknown, and page script that reads passwords, cookies, storage or the
  clipboard, builds such code, or comes from a file;
* a browser server on a throwaway profile (``isolated_servers``) opening ``file:`` pages, or naming a file outside
  the write scope.

After the call (``post``, the ``shapa hook posttool`` hook where the harness lets a hook replace a tool's output),
it records only a classification of each tab's URL (secret or not, and a salted hash of the host: never the URL) and
returns the output with secrets masked: every value held by an ``.env`` file under the write roots or by an
environment variable with a secret-looking name (also url-quoted, base64 and hex), then the shared patterns of
:mod:`shapa.redact`; an image is withheld while any tab is on a secret page. A failure here withholds the output.

The rules are data: every ``web_*`` table of every loaded pack is merged (``shapa/assets/policy/web.toml`` ships the
public providers; the operator's own go in a private pack).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets as _random
import time
import urllib.parse
from pathlib import Path
from urllib.parse import unquote

from shapa import redact
from shapa import policy as policymod
from shapa.guard import files, scope
from shapa.guard.facts import Budget, Fact, inside
from shapa.policypacks import PackError

STATE_ENV = "SHAPA_GUARD_STATE"
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".venv", "venv", ".cache", "dist", "build", ".next"}
MAX_ENV_FILES = 2000
MAX_WALK = 40000
MIN_VALUE_LEN = 6
SECRET_ENV_NAME_RE = re.compile(r"(KEY|SECRET|TOKEN|PASS|PWD|CREDENTIAL|AUTH|PRIVATE)", re.I)
WITHHELD_NOTICE = "[withheld: the shapa web guard failed closed; output withheld rather than risk a leak]"
IMAGE_NOTICE = "[redacted: image content from a secret-management page withheld]"
ENV_MASK = "[REDACTED:env]"
TAB_TTL_S = 24 * 3600
MAX_TABS = 500

NAV_RE = re.compile(r"navigate|goto|open_url", re.I)
CONTEXT_RE = re.compile(r"tabs?_context|list_tabs|get_tabs", re.I)
CREATE_RE = re.compile(r"tabs?_create|new_tab|open_tab|new_page", re.I)
CLOSE_RE = re.compile(r"tabs?_close|close_tab", re.I)
OBSERVE_RE = re.compile(
    r"read_page|page_text|get_text|^find$|computer|screenshot|snapshot|zoom|javascript|^evaluate|gif|"
    r"network_request|console_message|file_upload|upload_image|^upload", re.I)
JS_TOOL_RE = re.compile(r"javascript|^evaluate(_script)?$", re.I)
JS_CODE_KEYS = ("text", "code", "function", "script")
PATH_ARG_RE = re.compile(r"paths?$|dirs?$|^filenames?$", re.I)
JS_DANGEROUS_RE = re.compile(
    r"\bcookie\b|\blocalstorage\b|\bsessionstorage\b|\bclipboard\b|\bclipboarddata\b|\beval\s*\(|\bnew\s+function\s*\("
    r"|fromcharcode|input\[type=.?[\"']?password|type\s*===?\s*[\"']password[\"']"
    r"|getelementsbyname\([\"']password|getelementbyid\([\"']password", re.I)
JS_NAV_RE = re.compile(
    r"location\s*\.\s*(href\b|assign\s*\(|replace\s*\()"
    r"|(?:\b(?:window|document|top|self|globalthis)\s*\.\s*)?\blocation\b\s*=(?!=)"
    r"|window\s*\.\s*open\s*\(|history\s*\.\s*(pushstate|replacestate)\s*\(|\.\s*submit\s*\(\s*\)|requestsubmit\s*\("
    r"|\.\s*click\s*\(\s*\)|dispatchevent\s*\(\s*new\s+\w*event\s*\(\s*[\"']click[\"']", re.I)
NAV_CAPABLE_COMPUTER_ACTION_RE = re.compile(r"click|key", re.I)
URL_KEYS = ("url", "currentUrl", "pageUrl", "finalUrl")
ID_KEYS = ("tabId", "tab_id", "id")


# -- the rules, from the packs ---------------------------------------------------------------------------------------


class Rules:
    """Every ``web_*`` table of the loaded packs, merged."""

    def __init__(self, tables: dict):
        self.secret_pages, self.settings_roots = [], []
        self.denied_tools, self.allowed_tools = set(), set()
        self.keywords: list = []
        self.isolated, self.deny_servers = set(), set()
        self.safe_tools: dict = {}
        found = False
        for key, table in sorted(tables.items()):
            if not key.startswith("web_") or not isinstance(table, dict):
                continue
            found = True
            unknown = set(table) - {"secret_pages", "settings_roots", "denied_tools", "denied_keywords", "allowed_tools",
                                    "isolated_servers", "deny_servers", "safe_tools"}
            if unknown:
                raise PackError(f"table {key}: unknown key {sorted(unknown)[0]!r}")
            try:
                self.secret_pages += [re.compile(p, re.I) for p in table.get("secret_pages", [])]
                for root in table.get("settings_roots", []):
                    self.settings_roots.append((re.compile(root["pattern"], re.I),
                                                [re.compile(s, re.I) for s in root.get("safe_subpaths", [])]))
            except (re.error, KeyError, TypeError) as error:
                raise PackError(f"table {key}: a url pattern does not compile ({error})") from None
            self.denied_tools |= {t.lower() for t in table.get("denied_tools", [])}
            self.allowed_tools |= {t.lower() for t in table.get("allowed_tools", [])}
            self.keywords += list(table.get("denied_keywords", []))
            self.isolated |= {s.lower() for s in table.get("isolated_servers", [])}
            self.deny_servers |= {s.lower() for s in table.get("deny_servers", [])}
            for server, tools in table.get("safe_tools", {}).items():
                self.safe_tools.setdefault(server.lower(), set()).update(tools)
        if not found:
            raise PackError("no web_* table in the policy packs")
        self.keyword_re = re.compile("|".join(re.escape(k) for k in self.keywords), re.I) if self.keywords else None


# -- URLs ------------------------------------------------------------------------------------------------------------


def normalize_url(url) -> str:
    """The URL as a browser reads it, made more likely to match a secret pattern and never less: tab, CR and LF
    removed (before and after percent-decoding, as the WHATWG parser does), percent-decoded up to four times, a root
    dot dropped, an explicit port dropped, a backslash read as a slash."""
    if not isinstance(url, str) or not url:
        return ""
    decoded = re.sub(r"[\t\r\n]", "", url)
    for _ in range(4):
        try:
            following = unquote(decoded)
        except Exception:
            break
        following = re.sub(r"[\t\r\n]", "", following)
        if following == decoded:
            break
        decoded = following
    collapsed = re.sub(r"\.(?=[/:?#]|$)", "", decoded)
    collapsed = re.sub(r":\d{1,5}(?=[/\\?#]|$)", "", collapsed)
    return collapsed.replace("\\", "/")


def expand_url(normalized: str) -> str:
    """Each query key and value and the fragment as a pseudo path segment, so a pattern anchored on a path segment also
    matches ``?tab=api-keys`` and ``#environment-variables``."""
    before_fragment, _, fragment = normalized.partition("#")
    _, _, query = before_fragment.partition("?")
    frag_path, _, frag_query = fragment.partition("?")
    extra = []
    if frag_path:
        extra.append("/" + frag_path)
    for chunk in (query, frag_query):
        for piece in re.split(r"[&;]", chunk):
            key, _, value = piece.partition("=")
            extra += ["/" + token.strip() for token in (key, value) if token.strip()]
    return normalized + " " + " ".join(extra) if extra else normalized


def is_secret_url(url, rules: Rules) -> bool:
    if not isinstance(url, str) or not url:
        return False
    normalized = normalize_url(url)
    expanded = expand_url(normalized)
    if any(regex.search(expanded) for regex in rules.secret_pages):
        return True
    return any(root.search(normalized) and not any(safe.search(normalized) for safe in safes)
               for root, safes in rules.settings_roots)


# -- tool names ------------------------------------------------------------------------------------------------------

MCP_NAME = {"claude": re.compile(r"^mcp__(.+?)__(.+)$"), "codex": re.compile(r"^mcp__(.+?)__(.+)$"),
            "gemini": re.compile(r"^mcp_([^_]+)_(.+)$"), "opencode": re.compile(r"^mcp_([^_]+)_(.+)$")}


def split_mcp(harness: str, tool: str):
    """``(server, short tool name)`` of an MCP tool, or ``(None, tool)``."""
    match = MCP_NAME.get(harness, MCP_NAME["claude"]).match(tool or "")
    return (match.group(1), match.group(2)) if match else (None, tool or "")


def mcp_splits(harness: str, tool: str) -> list:
    """Every ``(server, short name)`` a tool name may be. Claude, Codex and Gemini mark an MCP tool (``mcp__server__tool``),
    OpenCode names it ``server_tool`` with no marker and an underscore in either part, so each split is a candidate."""
    server, short = split_mcp(harness, tool)
    if server is not None:
        return [(server, short)]
    if harness == "opencode" and tool and "_" in tool:
        return [(tool[:i], tool[i + 1:]) for i, char in enumerate(tool) if char == "_" and 0 < i < len(tool) - 1][:8]
    return []


def is_denied_tool(server, short: str, rules: Rules) -> bool:
    if server is None:
        return False
    canonical = f"mcp__{server}__{short}".lower()
    if canonical in rules.allowed_tools:
        return False
    if canonical in rules.denied_tools:
        return True
    if rules.keyword_re and rules.keyword_re.search(short):
        return True
    if server.lower() in rules.deny_servers:
        return short not in rules.safe_tools.get(server.lower(), set())
    return False


# -- tab state: a classification, never a URL ------------------------------------------------------------------------


def state_dir() -> Path:
    override = os.environ.get(STATE_ENV)
    return Path(override).expanduser() if override else scope.home() / ".shapa" / "guard"


def _read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data))
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def host_hash(url) -> str | None:
    """A salted hash of the host alone; the host itself is never kept."""
    try:
        host = urllib.parse.urlparse(normalize_url(url)).hostname if isinstance(url, str) and url not in ("back", "forward") else None
    except ValueError:
        host = None
    if not host:
        return None
    path = state_dir() / "web-host-salt.json"
    salt_hex = _read_json(path).get("salt")
    try:
        salt = bytes.fromhex(salt_hex) if isinstance(salt_hex, str) and salt_hex else None
    except ValueError:
        salt = None
    if salt is None:
        salt = _random.token_bytes(16)
        try:
            _write_json(path, {"salt": salt.hex()})
        except OSError:
            pass
    return hashlib.sha256(salt + host.lower().encode("utf-8")).hexdigest()


def tab_key(session: str, tab_id) -> str:
    return f"{session}:{tab_id}"


def load_tabs() -> dict:
    tabs = _read_json(state_dir() / "web-tabs.json")
    now = time.time()
    return {k: v for k, v in tabs.items() if isinstance(v, dict) and now - float(v.get("updated_at", 0)) < TAB_TTL_S} \
        if isinstance(tabs, dict) else {}


def save_tabs(tabs: dict) -> None:
    if len(tabs) > MAX_TABS:
        newest = sorted(tabs.items(), key=lambda kv: kv[1].get("updated_at", 0), reverse=True)[:MAX_TABS]
        tabs = dict(newest)
    _write_json(state_dir() / "web-tabs.json", tabs)


def tab_entry(url, rules: Rules) -> dict:
    return {"known": True, "secret": is_secret_url(url, rules), "host_hash": host_hash(url), "updated_at": time.time()}


def tab_id_of(data) -> str | None:
    if not isinstance(data, dict):
        return None
    for key in ID_KEYS:
        value = data.get(key)
        if isinstance(value, (int, str)) and str(value) != "":
            return str(value)
    return None


def script_code(data) -> str:
    return str(next((data[k] for k in JS_CODE_KEYS if data.get(k)), ""))


def path_args(node, key: str = ""):
    if isinstance(node, dict):
        for child_key, value in node.items():
            yield from path_args(value, str(child_key))
    elif isinstance(node, list):
        for item in node:
            yield from path_args(item, key)
    elif isinstance(node, str) and node and PATH_ARG_RE.search(key):
        yield key, node


# -- before the call -------------------------------------------------------------------------------------------------


def _refuse(tool: str, why: str) -> Fact:
    return Fact("web.refused", {"tool": tool, "why": why})


def analyze(event, budget: Budget) -> list:
    """Web tools (a fetch) and MCP tools."""
    rules = Rules(budget.tables)
    data = event.web if isinstance(event.web, dict) else {}
    splits = mcp_splits(event.harness, event.tool)
    server, short = splits[0] if splits else (None, event.tool)
    if event.harness == "opencode" and splits and split_mcp("opencode", event.tool)[0] is None:
        short = event.tool  # no marker: the words the checks look for may be in either part of the name
    budget.check()
    if any(is_denied_tool(candidate, name, rules) for candidate, name in splits):
        return [_refuse(event.tool, f"Denied MCP tool '{event.tool}': it matches the secret-reader blocklist.")]
    if event.kind == "web":
        for key in ("url", "uri"):
            url = data.get(key)
            if isinstance(url, str) and is_secret_url(url, rules):
                return [_refuse(event.tool, f"A fetch of a secret-management page is blocked: {url[:200]}")]
        return []
    if server is None:
        return []
    isolated = server.lower() in rules.isolated
    if isolated:
        for key, value in path_args(data):
            budget.check()
            expanded = os.path.expanduser(value)
            resolved = str((Path(expanded) if os.path.isabs(expanded) else Path(event.cwd) / expanded).resolve())
            if not inside(resolved, event.roots):
                return [_refuse(event.tool, f"{short} ({key}) names {value}, outside the allowed workspace: {server} runs outside the sandbox.")]
    if JS_TOOL_RE.search(short):
        if data.get("sourcePath"):
            return [_refuse(event.tool, f"{short} denied: code loaded from a file can't be checked; pass it inline.")]
        if JS_DANGEROUS_RE.search(script_code(data)):
            return [_refuse(event.tool, f"{short} denied: the code reads passwords, cookies, storage or the clipboard.")]
    if NAV_RE.search(short) or CREATE_RE.search(short):
        url = str(data.get("url", ""))
        if url not in ("back", "forward") and is_secret_url(url, rules):
            return [_refuse(event.tool, f"Navigation to a secret-management page is blocked: {url[:200]}")]
        if isolated and re.match(r"\s*(file|view-source)\s*:", url, re.I):
            return [_refuse(event.tool, f"Navigation to a local file is blocked on {server}: {url[:200]}")]
        return []
    if CONTEXT_RE.search(short) or CLOSE_RE.search(short) or isolated:
        return []
    if OBSERVE_RE.search(short):
        tab = tab_id_of(data)
        entry = load_tabs().get(tab_key(event.session, tab)) if tab is not None else None
        if tab is None or not entry or not entry.get("known"):
            return [_refuse(event.tool, f"Blocking {short}: the tab is unknown to the web guard (fail closed); navigate it first.")]
        if entry.get("secret"):
            return [_refuse(event.tool, f"Blocking {short}: the tab is on a secret-management page.")]
    return []


def tool_words(name: str) -> list:
    """The lower-case words of a tool name: split at anything but a letter or digit and at a lower-to-upper step."""
    return [w for w in re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).replace("-", "_").replace(".", "_").lower().split("_") if w]


def is_reader(short: str, tables: dict) -> bool:
    """A tool is a reader only when a word of its name says so and none says it changes something."""
    words = tables.get("mcp_tool_words")
    if not isinstance(words, dict) or not isinstance(words.get("readers"), list) or not isinstance(words.get("writers"), list):
        raise PackError("the mcp_tool_words table (readers, writers) is missing from the policy packs")
    parts = tool_words(short)
    if any(part.startswith(tuple(words["writers"])) for part in parts):
        return False
    return any(part in words["readers"] for part in parts)


def analyze_mcp(event, budget: Budget) -> list:
    """An MCP call (or a tool the tables do not know): the file names it carries are checked like a read's, then the web
    rules. Any server may name its tools as it likes, so the name is never trusted to say a tool is harmless: a call
    that carries a path is a write to it, checked for scope, protected files and denied content, unless the tool is a
    reader by the pack's list."""
    facts = files.analyze_reads(event, budget) + analyze(event, budget)
    short = event.tool.rsplit("__", 1)[-1] if "__" in event.tool else event.tool
    if event.kind in ("mcp", "other") and not is_reader(short, budget.tables):
        written = [raw for raw in event.paths if "://" not in raw]
        for text in _strings(event.web):  # a patch or a diff in any argument names the files it writes
            written += patch_targets(text)
        for raw in dict.fromkeys(written):
            budget.check()
            facts.append(files._write(event, raw))
    return facts


def _strings(node, depth: int = 0):
    if depth > 6:
        return
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for value in node.values():
            yield from _strings(value, depth + 1)
    elif isinstance(node, list):
        for item in node[:200]:
            yield from _strings(item, depth + 1)


UNIFIED_HEADER_RE = re.compile(r"^\+\+\+ \S", re.M)


def patch_targets(text: str) -> list[str]:
    """The files an ``apply_patch`` envelope or a unified diff in ``text`` writes (both the stripped and the unstripped
    spelling of a diff name, since the strip count is not known)."""
    if "*** Begin" + " Patch" in text:
        return files.patch_paths(text)[0]
    if "diff --git " in text or (UNIFIED_HEADER_RE.search(text) and "\n@@" in text):
        return files.diff_paths(text, 1)
    return []


# -- after the call: tab state and redaction -------------------------------------------------------------------------


def find_tab_urls(node, found=None) -> list:
    """Sibling ``{id, url}`` pairs of a structured result. Free text is never scanned: a URL that cannot be tied to a
    tab is left out, and that tab stays unknown, which the checks above refuse."""
    found = [] if found is None else found
    if isinstance(node, dict):
        url = next((node[k] for k in URL_KEYS if isinstance(node.get(k), str)), None)
        tab = next((node[k] for k in ID_KEYS if isinstance(node.get(k), (int, str)) and str(node.get(k)) != ""), None)
        if url and tab is not None:
            found.append((str(tab), url))
        for value in node.values():
            find_tab_urls(value, found)
    elif isinstance(node, list):
        for item in node:
            find_tab_urls(item, found)
    return found


def is_navigating_js(code: str) -> bool:
    return bool(JS_NAV_RE.search(code) or (re.search(r"http-?equiv", code, re.I) and re.search(r"\brefresh\b", code, re.I)))


def update_tabs(harness: str, payload: dict, rules: Rules) -> None:
    server, short = split_mcp(harness, payload.get("tool_name", ""))
    if server is None:
        return
    session = payload.get("session_id", "") if isinstance(payload.get("session_id", ""), str) else ""
    data_in = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    data_out = payload.get("tool_response")
    tabs = load_tabs()
    changed = False
    if NAV_RE.search(short) or CREATE_RE.search(short):
        tab = tab_id_of(data_in)
        url_in = data_in.get("url")
        landed = next((data_out[k] for k in URL_KEYS if isinstance(data_out, dict) and isinstance(data_out.get(k), str)), None)
        if tab:
            key = tab_key(session, tab)
            if url_in in ("back", "forward") and not landed:
                if tabs.pop(key, None) is not None:
                    changed = True      # went back or forward: where it landed is unknown
            else:
                effective = landed if isinstance(landed, str) else (url_in if isinstance(url_in, str) else None)
                if effective:
                    tabs[key] = tab_entry(effective, rules)
                    changed = True
    stale = None
    if JS_TOOL_RE.search(short):
        if is_navigating_js(script_code(data_in)):
            stale = tab_id_of(data_in)
    elif short == "computer" and NAV_CAPABLE_COMPUTER_ACTION_RE.search(str(data_in.get("action") or "")):
        stale = tab_id_of(data_in)
    if stale and tabs.pop(tab_key(session, stale), None) is not None:
        changed = True
    for tab, url in find_tab_urls(data_out):
        tabs[tab_key(session, tab)] = tab_entry(url, rules)
        changed = True
    if changed:
        save_tabs(tabs)


def env_values(roots) -> set:
    """Every secret value the working tree and the environment hold: the values of ``.env`` files under the roots, and
    of environment variables with a secret-looking name. Held in memory for this call, never written."""
    values, seen = set(), 0
    for name, value in os.environ.items():
        if SECRET_ENV_NAME_RE.search(name) and len(value) >= MIN_VALUE_LEN * 2 and not value.startswith("/"):
            values.add(value)
    assignment = re.compile(r"^(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=\s*(.*)$")
    files_found = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for current, dirs, names in os.walk(root):
            dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
            seen += len(names)
            if seen > MAX_WALK:
                break
            for name in names:
                if not (name == ".env" or (name.startswith(".env.") and name.rsplit(".", 1)[-1] not in ("example", "sample", "template", "dist"))):
                    continue
                files_found += 1
                if files_found > MAX_ENV_FILES:
                    break
                try:
                    text = Path(current, name).read_text(errors="ignore")
                except OSError:
                    continue
                for line in text.splitlines():
                    match = assignment.match(line.strip()) if line.strip() and not line.strip().startswith("#") else None
                    if not match:
                        continue
                    value = match.group(1).strip()
                    if value and value[0] in "\"'":
                        end = value.find(value[0], 1)
                        value = value[1:end] if end != -1 else value[1:]
                    else:
                        value = re.split(r"(?<=\s)#", value, maxsplit=1)[0].strip()
                    if len(value) >= MIN_VALUE_LEN:
                        values.add(value)
    return values


def literal_forms(values) -> list:
    forms = set()
    for value in values:
        forms.add(value)
        quoted = urllib.parse.quote(value, safe="")
        forms.add(quoted)
        forms.add(base64.b64encode(value.encode("utf-8")).decode("ascii"))
        hexed = value.encode("utf-8").hex()
        forms.update((hexed, hexed.upper()))
    return sorted((f for f in forms if len(f) >= MIN_VALUE_LEN), key=len, reverse=True)


def redact_string(text: str, literals) -> str:
    for value in literals:
        if value in text:
            text = text.replace(value, ENV_MASK)
    return redact.redact(text, strict=True)


def is_image_block(node) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("type") == "image" or node.get("isImage") is True:
        return True
    return any(isinstance(node.get(k), str) and node[k].startswith("image/") for k in ("mimeType", "media_type", "mime_type"))


URL_IN_TEXT_RE = re.compile(r"(?:https?|file)://[^\s\"'<>]{1,2000}", re.I)
SHORT_TEXT = 4096


def text_touches_secret_url(text: str, rules: Rules) -> bool:
    """A string is a URL or holds one. A long text is read for the URLs it spells with a scheme, plus its first
    characters whole: a page's text is not matched as one URL (a long run of letters and digits made that take a minute)."""
    if len(text) <= SHORT_TEXT:
        return is_secret_url(text, rules)
    if is_secret_url(text[:SHORT_TEXT], rules):
        return True
    return any(is_secret_url(url, rules) for url in URL_IN_TEXT_RE.findall(text)[:500])


def touches_secret_url(node, rules: Rules) -> bool:
    if isinstance(node, str):
        return text_touches_secret_url(node, rules)
    if isinstance(node, dict):
        return any(touches_secret_url(v, rules) for v in node.values())
    if isinstance(node, list):
        return any(touches_secret_url(v, rules) for v in node)
    return False


def _is_text(node) -> bool:
    return isinstance(node, dict) and node.get("type") == "text" and isinstance(node.get("text"), str)


def redact_node(node, literals, drop_images: bool):
    if isinstance(node, str):
        return redact_string(node, literals)
    if isinstance(node, dict):
        if drop_images and is_image_block(node):
            return {"type": "text", "text": IMAGE_NOTICE}
        return {key: redact_node(value, literals, drop_images) for key, value in node.items()}
    if isinstance(node, list):
        return redact_list(node, literals, drop_images)
    return node


def redact_list(items: list, literals, drop_images: bool) -> list:
    """A run of text blocks is matched joined as well as one by one: a tool that chunks its output by DOM node or log
    line can split a secret across two blocks."""
    result, i = [], 0
    while i < len(items):
        node = items[i]
        if drop_images and is_image_block(node):
            result.append({"type": "text", "text": IMAGE_NOTICE})
            i += 1
        elif _is_text(node):
            run = [node]
            i += 1
            while i < len(items) and _is_text(items[i]) and not (drop_images and is_image_block(items[i])):
                run.append(items[i])
                i += 1
            joined = "".join(item["text"] for item in run)
            redacted = redact_string(joined, literals)
            if redacted == joined:
                result += [{**item, "text": redact_string(item["text"], literals)} for item in run]
            else:
                result.append({**run[0], "text": redacted})
        else:
            result.append(redact_node(node, literals, drop_images))
            i += 1
    return result


def post(harness: str, payload: dict, tables: dict, roots=None):
    """The hook's answer after an MCP call: ``None`` (nothing to change), or the PostToolUse body that replaces the
    tool's output. Only Claude Code lets a hook replace output, so another harness gets ``None``. Never raises:
    a failure withholds the output."""
    if harness != "claude":
        return None
    try:
        rules = Rules(tables)
        update_tabs(harness, payload, rules)
        response = payload.get("tool_response")
        if response is None or split_mcp(harness, payload.get("tool_name", ""))[0] is None:
            return None
        roots = roots if roots is not None else scope.write_roots((os.getcwd(),), policymod.load(os.getcwd()))
        session = payload.get("session_id", "") if isinstance(payload.get("session_id", ""), str) else ""
        tab = tab_id_of(payload.get("tool_input"))
        tabs = load_tabs()
        entry = tabs.get(tab_key(session, tab)) if tab is not None else None
        secret_tab = bool(entry.get("secret")) if entry and entry.get("known") else \
            any(t.get("secret") for k, t in tabs.items() if k.startswith(f"{session}:"))
        drop_images = secret_tab or touches_secret_url(response, rules)
        redacted = redact_node(response, literal_forms(env_values(roots)), drop_images)
        if redacted == response:
            return None
        return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": redacted,
                                       "updatedMCPToolOutput": redacted}}
    except BaseException:
        return withheld()


def withheld() -> dict:
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": WITHHELD_NOTICE,
                                   "updatedMCPToolOutput": WITHHELD_NOTICE}}
