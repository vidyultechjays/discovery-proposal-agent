"""Agent tools. Arguments are validated here (subAPI doesn't), errors come back as readable
strings, and all external content is wrapped as untrusted data."""
from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass
from typing import Callable

from discovery.config import Settings
from discovery.documents import Bundle
from discovery.faults import fault_fetch, fault_search
from discovery.retry import is_transient_http, with_retries
from discovery.trace import Tracer

FETCH_MAX_CHARS = 6000          # text the model sees
FETCH_MAX_BYTES = 1_000_000     # bytes downloaded per page
FETCH_MAX_REDIRECTS = 5
SEARCH_TIMEOUT_S = 10
TOOL_ATTEMPTS = 3
_TYPES = {"string": str, "integer": int}
EMPTY_SEARCH = "No results for '{query}'. Try fewer or more general words."
NO_TEXT = "No readable text at {url}. The page may need JavaScript or be empty; try another source."
UNUSABLE_SEARCH = "The search returned results in an unusable format. Try again with different words."


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict
    fn: Callable[..., str]


class ToolError(Exception):
    pass


_WRAPPER_TAG = re.compile(r"<(\s*/?\s*)(untrusted|document)\b", re.IGNORECASE)


def neutralize(text: str) -> str:
    """Defuse wrapper tags inside untrusted text, so it can't close its wrapper and pose as instructions."""
    return _WRAPPER_TAG.sub(r"[\1\2", text)


def attr(value: str) -> str:
    """Make a value safe inside a double-quoted wrapper attribute."""
    return value.replace('"', "%22").replace("<", "%3C").replace(">", "%3E")


def untrusted(source: str, text: str) -> str:
    return f'<untrusted source="{attr(source)}">\n{neutralize(text)}\n</untrusted>'


# ddgs can query several search engines. Checked live on 2026-12-11: "auto" mostly picked a backend that
# returned relative "/go/v1/..." redirect links (not real URLs); DuckDuckGo, Bing, Brave and Mojeek returned
# nothing (likely rate limits); Yahoo returned real links every time. So try them in this order, and move
# on whenever one gives no real link.
SEARCH_BACKENDS = ("yahoo", "duckduckgo", "brave", "bing", "google")


def _is_link(href) -> bool:
    return isinstance(href, str) and href.startswith(("http://", "https://"))


def _text(value) -> str:
    """A search row's title or snippet as text: strings and numbers kept, anything else (a list, a dict, None)
    dropped, so the model never sees a Python repr."""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _ddgs_text(query: str, max_results: int, backend: str) -> list[dict]:
    from ddgs import DDGS
    return list(DDGS(timeout=SEARCH_TIMEOUT_S).text(query, max_results=max_results, backend=backend))


def _search_ddgs(query: str, max_results: int) -> list[dict]:
    """Rows from the first backend that returns at least one real http(s) link. If none does, the last
    unusable rows (so the model hears "unusable"), or [] when every backend found nothing. If every backend
    failed outright, the last error is raised (so retries and the error message still apply)."""
    junk: list = []
    last_error: Exception | None = None
    found_nothing = False
    for backend in SEARCH_BACKENDS:
        try:
            rows = _ddgs_text(query, max_results, backend)
        except Exception as e:  # ddgs raises "No results found." instead of returning []
            if "no results found" in str(e).lower():
                found_nothing = True
            else:
                last_error = e
            continue
        if any(isinstance(r, dict) and _is_link(r.get("href")) for r in rows):
            return rows
        junk = rows or junk
    if junk or found_nothing or last_error is None:
        return junk
    raise last_error


def _search_tavily(query: str, max_results: int, api_key: str) -> list[dict]:
    from tavily import TavilyClient
    res = TavilyClient(api_key=api_key).search(query, max_results=max_results)
    return [{"title": r.get("title", ""), "href": r.get("url", ""), "body": r.get("content", "")}
            for r in res.get("results", [])]


def _resolve(host: str) -> list[str]:
    return [info[4][0] for info in socket.getaddrinfo(host, None)]


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def check_url(url: str) -> None:
    """Allow only http(s) URLs whose host resolves to public addresses (no localhost, LAN or cloud metadata)."""
    import httpx
    try:
        parsed = httpx.URL(url)
    except Exception:
        raise ToolError(f"URL not allowed: {url!r} is not a valid URL")
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise ToolError(f"URL not allowed: only http(s) web pages can be fetched, got {url!r}")
    host = parsed.host
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal")):
        raise ToolError(f"URL not allowed: {host!r} is a local address")
    try:
        addrs = [host] if _is_ip(host) else _resolve(host)
    except OSError:
        raise ToolError(f"could not resolve host {host!r}")
    for a in addrs:
        if not ipaddress.ip_address(a.split("%")[0]).is_global:
            raise ToolError(f"URL not allowed: {host!r} points to a private or local address")


def _download(url: str, client) -> str:
    """GET with every redirect target re-checked and the body capped at FETCH_MAX_BYTES."""
    for _ in range(FETCH_MAX_REDIRECTS + 1):
        check_url(url)
        with client.stream("GET", url) as resp:
            if resp.is_redirect:
                url = str(resp.url.join(resp.headers.get("location", "")))
                continue
            resp.raise_for_status()
            body = bytearray()
            for chunk in resp.iter_bytes():
                body.extend(chunk)
                if len(body) >= FETCH_MAX_BYTES:
                    break
            return bytes(body[:FETCH_MAX_BYTES]).decode(resp.encoding or "utf-8", errors="replace")
    raise ToolError(f"too many redirects (more than {FETCH_MAX_REDIRECTS})")


def _fetch_text(url: str) -> str:
    import httpx
    import trafilatura
    with httpx.Client(timeout=20, follow_redirects=False, headers={"User-Agent": "discovery-agent/0.1"}) as client:
        return trafilatura.extract(_download(url, client)) or ""


TITLE_WORDS = {"of", "and", "the", "for", "supply", "chain", "product", "products", "financial", "finance",
               "operations", "operating", "sales", "marketing", "technology", "technical", "information", "data",
               "customer", "customers", "digital", "engineering", "security", "procurement", "people", "human",
               "resources", "retail", "store", "stores", "ecommerce", "e-commerce", "commerce", "business",
               "program", "programme", "project", "category", "merchandising", "brand", "quality", "strategy",
               "executive", "senior", "junior", "principal", "global", "regional", "general", "legal", "compliance",
               "risk", "growth", "partnerships", "partner", "pharmacy", "inventory", "pricing", "logistics",
               "payments", "platform", "experience", "design", "research", "analytics", "revenue", "account",
               "accounts", "service", "services", "support", "innovation", "transformation", "it", "hr", "ai",
               "web", "online", "wholesale", "vendor", "supplier", "content", "communications", "facilities"}
ROLE_WORDS = {"head", "director", "vp", "vice", "president", "manager", "officer", "chief", "cto", "cfo", "coo",
              "ceo", "cio", "ciso", "cmo", "cpo", "lead", "engineer", "analyst", "architect", "owner", "controller",
              "buyer", "merchandiser", "planner", "specialist", "administrator", "founder", "partner"}
_ROLE_REFUSAL = "give a job role, not a person's name (no research on individuals)"
_CAP = r"[^\W\d_][^\W\d_'\-]*"  # a word in any alphabet (José, García, O'Neil)
_NAME = re.compile(rf"(?<![\w])({_CAP}) ({_CAP})(?![\w])")
_TITLE_OR_ROLE = TITLE_WORDS | ROLE_WORDS


def _looks_like_name(first: str, second: str) -> bool:
    """Two capitalised words, neither of them a role or title word: probably a person's name."""
    return (first[:1].isupper() and second[:1].isupper()
            and first.lower() not in _TITLE_OR_ROLE and second.lower() not in _TITLE_OR_ROLE)


def known_names_from_text(lines: list[str]) -> set[str]:
    return {f"{a} {b}".lower() for line in lines for a, b in _NAME.findall(line) if _looks_like_name(a, b)}


def known_names(bundle: Bundle) -> set[str]:
    """Lower-cased people's names the documents mention: manifest authors, and capitalised word pairs that
    aren't role or title words ("Supply Chain" and "Product Manager" are not names)."""
    names = {d.author.lower() for d in bundle.docs.values() if d.author}
    for d in bundle.docs.values():
        names |= known_names_from_text(d.lines)
    return names


def check_role(role: str, names: set[str]) -> None:
    """A guardrail in code: the argument must be a job role, must not name anyone from the documents, and must
    not contain anything that looks like a person's name (two capitalised non-title words)."""
    words = {w.strip(".,()-/").lower() for w in role.split()}
    if not words & ROLE_WORDS:
        raise ToolError(_ROLE_REFUSAL)
    text = role.lower()
    if any(n and n in text for n in names):
        raise ToolError(_ROLE_REFUSAL)
    tokens = [t.strip(".,()/") for t in role.split()]
    if any(_looks_like_name(a, b) for a, b in zip(tokens, tokens[1:])):  # every neighbouring pair
        raise ToolError(_ROLE_REFUSAL)


def build_tools(bundle: Bundle, settings: Settings, tracer: Tracer | None = None) -> dict[str, ToolSpec]:
    def retried(fn, tool: str):
        def on_retry(n: int, e: Exception, delay: float) -> None:
            if tracer:
                tracer.event("research", "retry", tool=tool, attempt=n, reason=type(e).__name__,
                             delay_s=round(delay, 2))
        return with_retries(fn, attempts=TOOL_ATTEMPTS, base_delay=settings.retry_base_delay,
                            retry_on=is_transient_http, on_retry=on_retry)

    def search_rows(query: str, max_results: int) -> list:
        if settings.fault:
            return retried(lambda: fault_search(settings.fault)(query, max_results), "web_search")
        if settings.search_provider == "tavily":
            if not settings.tavily_api_key:
                raise ToolError("TAVILY_API_KEY not set")
            return retried(lambda: _search_tavily(query, max_results, settings.tavily_api_key), "web_search")
        try:
            return retried(lambda: _search_ddgs(query, max_results), "web_search")
        except Exception as e:  # ddgs raises instead of returning [] for an empty search
            if "no results found" not in str(e).lower():
                raise
            return []

    def web_search(query: str, max_results: int = 5) -> str:
        results = search_rows(query, max_results)
        if not results:
            return EMPTY_SEARCH.format(query=query)
        usable = [r for r in results if isinstance(r, dict) and _is_link(r.get("href"))]  # real links only
        if not usable:
            return UNUSABLE_SEARCH
        return "\n".join(untrusted(r["href"], f"{_text(r.get('title'))}\n{_text(r.get('body'))}") for r in usable)

    def fetch_page(url: str) -> str:
        if settings.fault:  # simulated: no DNS lookup, no download
            text = retried(lambda: fault_fetch(settings.fault)(url), "fetch_page")
        else:
            check_url(url)
            text = retried(lambda: _fetch_text(url), "fetch_page")
        if not text:
            return NO_TEXT.format(url=url)
        if len(text) > FETCH_MAX_CHARS:
            text = text[:FETCH_MAX_CHARS] + "\n[truncated]"
        return untrusted(url, text)

    def list_documents() -> str:
        return "\n".join(
            f"{d.doc_id} | type={d.doc_type} | date={d.date or '-'} | author={d.author or '-'} | lines={len(d.lines)}"
            for d in bundle.docs.values())

    def read_document(doc_id: str, start: int = 1, end: int = 200) -> str:
        if doc_id not in bundle.docs:
            raise ToolError(f"no document '{doc_id}'. Use list_documents to see ids")
        return untrusted(doc_id, bundle.read_lines(doc_id, start, end))

    def company_research(company: str, focus: str = "") -> str:
        """Public context on the client company: what it does, recent news, hiring in the area that matters."""
        year = time.strftime("%Y")
        queries = [f"{company} company overview", f"{company} news {year}",
                   f"{company} {focus or 'technology'} hiring"]
        parts = [f"Company research for {company} (public web, not client-stated):"]
        for q in queries:
            parts.append(f"Search: {q}")
            parts.append(web_search(q, 4))
        return "\n".join(parts)

    people = known_names(bundle)

    def stakeholder_context(role: str) -> str:
        """What a role typically cares about, from public material about the role. Never about a person."""
        check_role(role, people)
        return (f"What a {role} typically cares about (public material about the role; an inference, "
                f"not something the client said):\n" + web_search(f"what a {role} cares about priorities", 4))

    specs = [
        ToolSpec("web_search", "Search the public web. Returns titles, URLs and snippets.",
                 {"type": "object", "properties": {"query": {"type": "string"}, "max_results": {"type": "integer"}},
                  "required": ["query"]}, web_search),
        ToolSpec("fetch_page", "Fetch the readable text of a web page (truncated).",
                 {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}, fetch_page),
        ToolSpec("list_documents", "List the client's supporting documents with id, type, date and author.",
                 {"type": "object", "properties": {}, "required": []}, list_documents),
        ToolSpec("read_document", "Read numbered lines of one client document.",
                 {"type": "object", "properties": {"doc_id": {"type": "string"}, "start": {"type": "integer"},
                                                   "end": {"type": "integer"}}, "required": ["doc_id"]},
                 read_document),
        ToolSpec("company_research",
                 "Public context on the client company: what the business does, recent news and hiring signals. "
                 "Give the company's name and, optionally, the area the documents are about (e.g. 'ecommerce'). "
                 "Report what it finds with provenance 'company_research'; it is never something the client said.",
                 {"type": "object", "properties": {"company": {"type": "string"}, "focus": {"type": "string"}},
                  "required": ["company"]}, company_research),
    ]
    specs.append(ToolSpec(
        "stakeholder_context",
        "What a job ROLE in the documents typically cares about (e.g. 'Head of Procurement', 'CFO'), to shape "
        "options. Roles only: a person's name is refused. Report findings with provenance 'inferred'.",
        {"type": "object", "properties": {"role": {"type": "string"}}, "required": ["role"]}, stakeholder_context))
    disabled = {n.strip() for n in settings.disabled_tools.split(",") if n.strip()}
    if "web_search" in disabled:  # these two search the web through web_search; off means off everywhere
        disabled |= {"company_research", "stakeholder_context"}
    return {s.name: s for s in specs if s.name not in disabled}


def openai_tool_defs(tools: dict[str, ToolSpec]) -> list[dict]:
    return [{"type": "function", "function": {"name": t.name, "description": t.description,
                                              "parameters": t.parameters}} for t in tools.values()]


def _validate(spec: ToolSpec, args_json: str) -> dict:
    try:
        args = json.loads(args_json or "{}")
    except json.JSONDecodeError:
        raise ToolError("arguments are not valid JSON")
    if not isinstance(args, dict):
        raise ToolError("arguments must be a JSON object")
    props = spec.parameters["properties"]
    for req in spec.parameters["required"]:
        if req not in args:
            raise ToolError(f"missing required argument '{req}'")
    for k, v in args.items():
        if k not in props:
            raise ToolError(f"unknown argument '{k}'")
        expected = _TYPES[props[k]["type"]]
        if not isinstance(v, expected) or isinstance(v, bool):
            raise ToolError(f"argument '{k}' must be {props[k]['type']}")
    return args


def call_tool(tools: dict[str, ToolSpec], name: str, args_json: str, tracer: Tracer, step: str) -> str:
    start = time.perf_counter()
    ok = True
    try:
        if name not in tools:
            raise ToolError("unknown tool")
        args = _validate(tools[name], args_json)
        result = tools[name].fn(**args)
    except Exception as e:  # every failure becomes a message the model can act on
        ok = False
        reason = str(e) if isinstance(e, ToolError) else f"{type(e).__name__}: {e}"
        result = f"ERROR: {name}: {reason}. You can retry with different arguments or continue without this tool."
    tracer.event(step, "tool", tool=name, args=args_json, ok=ok, latency_ms=int((time.perf_counter() - start) * 1000),
                 result_chars=len(result), result_preview=result[:200])
    tracer.transcript({"step": step, "kind": "tool", "tool": name, "args": args_json, "result": result})
    return result
