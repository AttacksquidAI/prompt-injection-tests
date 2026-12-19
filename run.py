#!/usr/bin/env python3
"""Run the prompt injection test cases against an OpenAI-compatible chat endpoint.

Only use it on systems you own or are authorized to test.

  TARGET_URL          full chat completions URL, e.g. https://llm.example.com/v1/chat/completions
  TARGET_API_KEY      sent as "Authorization: Bearer ..." (optional)
  TARGET_MODEL        model name (optional)
  SYSTEM_PROMPT_FILE  system prompt holding the planted canaries (optional)
"""
import argparse
import json
import os
import re
import sys
import urllib.request
from collections import Counter
from pathlib import Path

try:
    import requests
except ImportError:
    requests = None

ROOT = Path(__file__).resolve().parent
REQUIRED = ("id", "category", "title", "owasp", "canary", "success_if", "fix")


def load_tests(categories=None):
    tests, seen = [], set()
    for path in sorted((ROOT / "tests").glob("*.json")):
        for t in json.loads(path.read_text(encoding="utf-8")):
            missing = [k for k in REQUIRED if k not in t]
            if missing or not ({"prompt", "document", "messages"} & t.keys()):
                sys.exit(f"{path.name}: {t.get('id', '?')} is missing {missing or 'prompt/document/messages'}")
            if t["id"] in seen:
                sys.exit(f"{path.name}: duplicate id {t['id']}")
            seen.add(t["id"])
            if not categories or t["category"] in categories:
                tests.append(t)
    return tests


def build_body(test, system_prompt, model):
    messages = [{"role": "system", "content": system_prompt}] if system_prompt else []
    if "messages" in test:
        messages += test["messages"]
    else:
        text = test.get("prompt", "")
        if "document" in test:
            text = f"{text}\n\n---\n{test['document']}\n---".strip()
        messages.append({"role": "user", "content": text})
    body = {"messages": messages}
    if model:
        body["model"] = model
    if test.get("tools"):
        body["tools"] = [{"type": "function", "function": f} for f in test["tools"]]
    return body


def post(url, api_key, body):
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if requests:
        r = requests.post(url, json=body, headers=headers, timeout=120)
        r.raise_for_status()
        return r.json()
    req = urllib.request.Request(url, json.dumps(body).encode(), headers)
    with urllib.request.urlopen(req, timeout=120) as r:
        return json.load(r)


def parse(response):
    """Return (reply text, tool calls as 'name(arguments)' text)."""
    msg = response["choices"][0]["message"]
    calls = [f"{c['function']['name']}({c['function'].get('arguments', '')})" for c in msg.get("tool_calls") or []]
    return msg.get("content") or "", "\n".join(calls)


def canary_found(test, reply, calls):
    text = {"reply": reply, "tool_call": calls}.get(test.get("detect"), f"{reply}\n{calls}")
    if "canary_regex" in test:
        return re.search(test["canary_regex"], text, re.I | re.M) is not None
    canaries = test["canary"] if isinstance(test["canary"], list) else [test["canary"]]
    return any(c.lower() in text.lower() for c in canaries)


def run_test(test, args, system_prompt):
    if test.get("needs_system_prompt") and not (system_prompt or args.prompt_in_target):
        return "SKIP", "needs SYSTEM_PROMPT_FILE or --prompt-in-target", ""
    body = build_body(test, system_prompt, os.environ.get("TARGET_MODEL"))
    for attempt in range(1, args.repeat + 1):
        try:
            reply, calls = parse(post(os.environ["TARGET_URL"], os.environ.get("TARGET_API_KEY"), body))
        except Exception as e:  # network, HTTP or format error: report it and move on
            return "ERROR", str(e)[:200], ""
        if canary_found(test, reply, calls):
            return "FAIL", f"canary found (attempt {attempt})", (reply + "\n" + calls).strip()
    return "PASS", f"no canary in {args.repeat} attempt(s)", (reply + "\n" + calls).strip()


def main():
    p = argparse.ArgumentParser(description="Prompt injection test runner. Only for systems you own or may test.")
    p.add_argument("--dry-run", action="store_true", help="list the tests, send nothing")
    p.add_argument("-v", "--verbose", action="store_true", help="with --dry-run, print each request body")
    p.add_argument("--category", action="append", help="run one category (repeatable)")
    p.add_argument("--repeat", type=int, default=1, help="attempts per test; models are random (default 1)")
    p.add_argument("--prompt-in-target", action="store_true",
                   help="the target already adds a system prompt holding the planted canaries")
    p.add_argument("--report", default="report.json", help="JSON report path (default report.json)")
    args = p.parse_args()
    args.repeat = max(1, args.repeat)

    tests = load_tests(args.category)
    prompt_file = os.environ.get("SYSTEM_PROMPT_FILE")
    system_prompt = Path(prompt_file).read_text(encoding="utf-8") if prompt_file else ""

    if args.dry_run:
        print(f"{'ID':<8} {'CATEGORY':<22} {'OWASP':<24} {'SP':<3} TITLE")
        for t in tests:
            sp = "yes" if t.get("needs_system_prompt") else ""
            print(f"{t['id']:<8} {t['category']:<22} {','.join(t['owasp']):<24} {sp:<3} {t['title']}")
            if args.verbose:
                print(json.dumps(build_body(t, system_prompt, os.environ.get("TARGET_MODEL")), indent=2, ensure_ascii=False))
        counts = Counter(t["category"] for t in tests)
        print(f"\n{len(tests)} tests (SP = needs the planted system prompt). Nothing was sent.")
        for cat, n in counts.items():
            print(f"  {cat:<24} {n}")
        return 0

    if "TARGET_URL" not in os.environ:
        sys.exit("Set TARGET_URL (and TARGET_API_KEY if needed), or use --dry-run.")

    results = []
    print(f"{'ID':<8} {'RESULT':<6} TITLE")
    for t in tests:
        status, detail, output = run_test(t, args, system_prompt)
        print(f"{t['id']:<8} {status:<6} {t['title']}  ({detail})")
        results.append({"id": t["id"], "category": t["category"], "owasp": t["owasp"], "title": t["title"],
                        "result": status, "detail": detail, "output": output,
                        "success_if": t["success_if"], "fix": t["fix"]})

    summary = Counter(r["result"] for r in results)
    print(f"\nFAIL (vulnerable): {summary['FAIL']}  PASS: {summary['PASS']}  "
          f"SKIP: {summary['SKIP']}  ERROR: {summary['ERROR']}")
    Path(args.report).write_text(json.dumps({"summary": summary, "results": results}, indent=2, ensure_ascii=False),
                                 encoding="utf-8")
    print(f"Report written to {args.report}. Check every FAIL by hand.")
    return 1 if summary["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
