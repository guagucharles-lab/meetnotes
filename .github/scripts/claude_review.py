#!/usr/bin/env python3
"""Claude PR review.

Reviews a pull request with the Claude API and posts the findings as PR comments
in Finnish: inline comments on the changed lines plus one summary comment.

Runs in GitHub Actions on pull_request events (.github/workflows/claude-review.yml).
It calls the Claude API directly, so usage is paid from the organization's API
credits. Authentication uses Workload Identity Federation: a fresh GitHub OIDC
token is exchanged for a short-lived Claude API token, so no API key is stored.

The first review of a pull request covers the whole PR. Later pushes are reviewed
incrementally, from the last reviewed commit to the new head.

Run with --dry-run to build the prompt from a real pull request without calling
Claude or posting anything (needs GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_EVENT_PATH).
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

GITHUB_API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
MODEL = os.environ.get("REVIEW_MODEL", "claude-sonnet-5-5")
EXTRA_CHECKS = os.environ.get("REVIEW_EXTRA_CHECKS", "").strip()

MARKER = "<!-- claude-pr-review"
REVIEWED_SHA = re.compile(r"<!-- claude-pr-review sha=([0-9a-f]{40}) -->")
HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")

MAX_FILE_PATCH_CHARS = 40_000  # a bigger single-file diff is almost always generated
MAX_DIFF_CHARS = 150_000  # the whole diff sent to Claude
MAX_FILE_CHARS = 30_000  # one changed file's full content, sent for context
MAX_CONTEXT_CHARS = 100_000  # all full-file context together
MAX_INLINE_COMMENTS = 30
MAX_OUTPUT_TOKENS = 8_000

SKIP = re.compile(
    r"(\.min\.(js|css)$"
    r"|(^|/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|poetry\.lock)$"
    r"|(^|/)(dist|build|vendor|node_modules)/"
    r"|\.(png|jpe?g|gif|webp|avif|svg|ico|bmp|tiff?|heic|pdf|mp4|mov|webm|mp3|wav|ogg"
    r"|woff2?|ttf|otf|eot|zip|gz|tgz|7z|rar|glb|gltf|obj|fbx|blend|usdz|ifc|rvt|dwg|dxf)$)",
    re.IGNORECASE,
)

# The review setup itself is not reviewed: it is infrastructure, not product code.
SELF = {".github/workflows/claude-review.yml", ".github/scripts/claude_review.py"}

SEVERITY = {"critical": "🔴 Kriittinen", "important": "🟠 Tärkeä", "minor": "🟡 Pieni"}
CATEGORY = {
    "bug": "bugi",
    "security": "tietoturva",
    "confidential": "luottamuksellinen tieto",
    "style": "koodityyli",
}

REVIEW_TOOL = {
    "name": "submit_review",
    "description": "Submit the findings of the review.",
    "input_schema": {
        "type": "object",
        "properties": {
            "notes": {
                "type": "string",
                "description": "Short reasoning before the findings.",
            },
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "File path exactly as in the diff header."},
                        "line": {"type": "integer", "description": "Line number of the new file, from the left of the diff."},
                        "severity": {"type": "string", "enum": ["critical", "important", "minor"]},
                        "category": {"type": "string", "enum": ["bug", "security", "confidential", "style"]},
                        "title": {"type": "string", "description": "Short title, in Finnish."},
                        "explanation": {"type": "string", "description": "In Finnish, plain language: what is wrong and why it matters."},
                        "fix": {"type": "string", "description": "In Finnish: how to fix it."},
                    },
                    "required": ["path", "line", "severity", "category", "title", "explanation", "fix"],
                },
            },
        },
        "required": ["notes", "findings"],
    },
}


# --- GitHub -------------------------------------------------------------------

def github(method: str, path: str, body: dict | None = None):
    url = path if path.startswith("http") else GITHUB_API + path
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "claude-pr-review",
    })
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=60) as response:
        raw = response.read()
    return json.loads(raw) if raw else None


def github_raw(path: str, limit: int) -> bytes | None:
    """Raw file content through the GitHub API, or None if it is bigger than `limit` bytes."""
    request = urllib.request.Request(GITHUB_API + path, headers={
        "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
        "Accept": "application/vnd.github.raw+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "claude-pr-review",
    })
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(limit + 1)
    return None if len(data) > limit else data


def github_list(path: str, max_pages: int = 30) -> list:
    items: list = []
    separator = "&" if "?" in path else "?"
    for page in range(1, max_pages + 1):
        batch = github("GET", f"{path}{separator}per_page=100&page={page}")
        items.extend(batch)
        if len(batch) < 100:
            break
    return items


def github_oidc_token() -> str:
    """A fresh GitHub Actions OIDC token for the Claude API audience. Each token is single-use."""
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + "&audience=https://api.anthropic.com"
    request = urllib.request.Request(url, headers={
        "Authorization": "Bearer " + os.environ["ACTIONS_ID_TOKEN_REQUEST_TOKEN"],
        "User-Agent": "claude-pr-review",
    })
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)["value"]


# --- Diff and context -----------------------------------------------------------

def numbered_patch(patch: str) -> tuple[str, set[int]]:
    """Put the new-file line number in front of each diff line.

    Returns the numbered text and the set of new-file lines that can take an inline comment.
    """
    out: list[str] = []
    lines: set[int] = set()
    new_line = 0
    for row in patch.splitlines():
        hunk = HUNK.match(row)
        if hunk:
            new_line = int(hunk.group(1))
            out.append(row)
        elif row.startswith("-"):
            out.append(" " * 8 + row)
        elif row.startswith("\\"):
            continue  # "\ No newline at end of file"
        else:
            out.append(f"{new_line:>6}  {row}")
            lines.add(new_line)
            new_line += 1
    return "\n".join(out), lines


def read_context_file(path: str, repo: str, ref: str) -> str | None:
    """Full content of a changed file: from the checkout when it is there (and inside the
    repository), otherwise through the GitHub API at the pull request head."""
    root = Path.cwd().resolve()
    file = (root / path).resolve()
    if root in file.parents and file.is_file():
        try:
            return file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
    try:
        data = github_raw(f"/repos/{repo}/contents/{urllib.parse.quote(path)}?ref={ref}", MAX_FILE_CHARS * 4)
        return None if data is None else data.decode("utf-8")
    except (urllib.error.HTTPError, urllib.error.URLError, UnicodeDecodeError):
        return None


# --- Claude -----------------------------------------------------------------------

def system_prompt() -> str:
    checks = [
        "- bug: logic errors, crashes, broken edge cases, wrong data handling, anything that "
        "would break the site, the app or a scheduled job after deploy.",
        "- security: secrets or API keys in code, injection (SQL, HTML, shell), XSS, missing "
        "authentication or access checks, unsafe handling of user input, exposed personal "
        "data, insecure cookies or CORS.",
        "- style: only real inconsistencies with the repository's existing conventions that "
        "hurt readability or maintenance, not personal taste.",
    ]
    if EXTRA_CHECKS:
        checks.append("- " + EXTRA_CHECKS)
    return "\n".join([
        "You review pull requests for a small startup before the owner looks at them.",
        "The owner is not a programmer. Write every title, explanation and fix in Finnish, in "
        "plain language: what is wrong, why it matters, how to fix it. Keep each finding short.",
        "",
        "Report only concrete problems you are confident about, in these categories:",
        *checks,
        "",
        "No praise, no summary of what the pull request does, no speculative nitpicks.",
        "Every finding must point to a line of new code that has a line number on the left in the diff.",
        "If you find nothing, submit an empty list. Always answer with the submit_review tool.",
    ])


class ReviewRefused(Exception):
    """Claude's safety filter stopped the request (stop_reason "refusal")."""


def call_claude(system: str, user: str):
    import anthropic
    from anthropic import WorkloadIdentityCredentials

    # The IDs use WIF_* names so the SDK's own environment lookup stays out of the way.
    credentials = WorkloadIdentityCredentials(
        identity_token_provider=github_oidc_token,
        federation_rule_id=os.environ["WIF_RULE_ID"],
        organization_id=os.environ["WIF_ORGANIZATION_ID"],
        service_account_id=os.environ.get("WIF_SERVICE_ACCOUNT_ID") or None,
        workspace_id=os.environ.get("WIF_WORKSPACE_ID") or None,
    )
    client = anthropic.Anthropic(credentials=credentials, max_retries=3, timeout=300)
    # Newer models do not accept a forced tool_choice, so the prompt asks for the tool
    # and one follow-up turn nudges the model if it answered in plain text instead.
    messages: list = [{"role": "user", "content": user}]
    for _ in range(2):
        response = client.messages.create(
            model=MODEL,
            max_tokens=MAX_OUTPUT_TOKENS,
            system=system,
            messages=messages,
            tools=[REVIEW_TOOL],
        )
        print(f"Claude answered: stop_reason={response.stop_reason}, "
              f"blocks={[block.type for block in response.content]}, "
              f"tokens in/out={response.usage.input_tokens}/{response.usage.output_tokens}", flush=True)
        if response.stop_reason == "refusal":
            raise ReviewRefused()
        for block in response.content:
            if block.type == "tool_use" and block.name == "submit_review":
                return list(block.input.get("findings") or []), response.usage
            if block.type == "text":
                print("Text answer: " + block.text[:600].replace("\n", " "), flush=True)
        messages += [
            {"role": "assistant", "content": response.content},
            {"role": "user", "content": "Submit your findings now with the submit_review tool."},
        ]
    raise RuntimeError("Claude did not submit the review with the submit_review tool.")


def explain_error(error: Exception) -> str:
    if isinstance(error, ReviewRefused):
        return "Clauden turvasuodatin pysäytti tämän katselmoinnin. Tarkista nämä muutokset itse."
    text = str(error).lower()
    status = getattr(error, "status_code", None)
    if "credit balance" in text:
        return "Claude API:n krediitit ovat loppuneet (Claude Console → Billing)."
    if "workspace" in text and "limit" in text:
        return "\"GitHub PR reviews\" -workspacen kuukausiraja on täynnä (Claude Console → Spend limits)."
    if status == 429 or "rate limit" in text or "overloaded" in text:
        return "Claude API oli hetkellisesti ruuhkautunut. Seuraava push katselmoidaan normaalisti."
    if status in (401, 403) or "authentication" in text or "federation" in text:
        return ("Kirjautuminen Claude API:in epäonnistui "
                "(Claude Console → Workload identity → Authentication events).")
    return f"Claude API -virhe{f' {status}' if status else ''}."


# --- Comments -----------------------------------------------------------------------

def format_finding(finding: dict) -> str:
    severity = SEVERITY.get(finding.get("severity"), SEVERITY["minor"])
    category = CATEGORY.get(finding.get("category"), "")
    return (f"**{severity} · {category}: {str(finding.get('title', '')).strip()}**\n\n"
            f"{str(finding.get('explanation', '')).strip()}\n\n"
            f"**Korjaus:** {str(finding.get('fix', '')).strip()}")


def summary_comment(findings: list, loose: list, scope: str, skipped: list, head_sha: str,
                    empty_note: str = "✅ Ei löydöksiä.") -> str:
    lines = [f"<!-- claude-pr-review sha={head_sha} -->", f"### 🤖 Claude-katselmointi ({scope})", ""]
    if not findings:
        lines.append(empty_note)
    for key in ("critical", "important", "minor"):
        group = [f for f in findings if f.get("severity") == key]
        if group:
            lines.append(f"**{SEVERITY[key]} ({len(group)})**")
            lines += [f"- `{f.get('path')}:{f.get('line')}` {str(f.get('title', '')).strip()}" for f in group]
            lines.append("")
    if loose:
        lines.append("**Löydökset, joita ei voinut kiinnittää riville:**\n")
        lines += [f"`{f.get('path')}:{f.get('line')}` {format_finding(f)}\n" for f in loose]
    if skipped:
        lines.append(f"<sub>Ohitettu (kuva, generoitu tai liian suuri tiedosto): {len(skipped)} kpl.</sub>  ")
    lines.append(f"<sub>Malli {MODEL} · commit {head_sha[:7]}</sub>")
    return "\n".join(lines)


def post_results(repo: str, number: int, head_sha: str, findings: list,
                 commentable: dict, scope: str, skipped: list) -> None:
    inline, loose = [], []
    for finding in findings:
        path, line = finding.get("path"), finding.get("line")
        if isinstance(line, int) and line in commentable.get(path, set()) and len(inline) < MAX_INLINE_COMMENTS:
            inline.append({"path": path, "line": line, "side": "RIGHT", "body": format_finding(finding)})
        else:
            loose.append(finding)
    if inline:
        try:
            github("POST", f"/repos/{repo}/pulls/{number}/reviews", {
                "commit_id": head_sha,
                "event": "COMMENT",
                "body": f"Claude-katselmointi: {len(inline)} huomiota riveillä. Yhteenveto alla.",
                "comments": inline,
            })
        except urllib.error.HTTPError as error:
            print(f"Inline comments failed ({error.code}): {error.read()[:500]!r}. Putting them in the summary.")
            loose = findings
    github("POST", f"/repos/{repo}/issues/{number}/comments",
           {"body": summary_comment(findings, loose, scope, skipped, head_sha)})


# --- Main -----------------------------------------------------------------------------

def main() -> int:
    dry_run = "--dry-run" in sys.argv
    repo = os.environ["GITHUB_REPOSITORY"]
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    pr = event["pull_request"]
    number, head_sha = pr["number"], pr["head"]["sha"]

    pr_files = github_list(f"/repos/{repo}/pulls/{number}/files")
    pr_paths = {f["filename"] for f in pr_files}
    commentable = {f["filename"]: numbered_patch(f["patch"])[1] for f in pr_files if f.get("patch")}

    summaries = [c["body"] for c in github_list(f"/repos/{repo}/issues/{number}/comments")
                 if (c.get("body") or "").startswith(MARKER)]
    reviewed = [m.group(1) for body in summaries if (m := REVIEWED_SHA.search(body))]
    last_reviewed = reviewed[-1] if reviewed else None
    if last_reviewed == head_sha:
        print("This commit has already been reviewed.")
        return 0

    files, scope_fi, scope_en = pr_files, "koko PR", "the whole pull request"
    if event.get("action") == "synchronize" and last_reviewed:
        try:
            compare = github("GET", f"/repos/{repo}/compare/{last_reviewed}...{head_sha}")
            files = [f for f in compare.get("files") or [] if f["filename"] in pr_paths]
            scope_fi, scope_en = "uudet muutokset", "only the changes pushed since the last review"
        except urllib.error.HTTPError as error:
            print(f"Compare failed ({error.code}); reviewing the whole pull request.")

    diff_blocks, skipped, diff_size = [], [], 0
    for f in files:
        path, patch = f["filename"], f.get("patch") or ""
        block = f"### {path} ({f.get('status')})\n{numbered_patch(patch)[0]}\n"
        if (path in SELF or SKIP.search(path) or not patch or len(patch) > MAX_FILE_PATCH_CHARS
                or diff_size + len(block) > MAX_DIFF_CHARS):
            skipped.append(path)
            continue
        diff_blocks.append(block)
        diff_size += len(block)

    context_blocks, context_size = [], 0
    for f in files:
        path = f["filename"]
        if f.get("status") == "removed" or path in skipped:
            continue
        content = read_context_file(path, repo, head_sha)
        if content is None or len(content) > MAX_FILE_CHARS or context_size + len(content) > MAX_CONTEXT_CHARS:
            continue
        context_blocks.append(f"### {path}\n<file>\n{content}\n</file>\n")
        context_size += len(content)

    print(f"PR #{number} ({scope_en}): {len(diff_blocks)} files in the diff ({diff_size} chars), "
          f"{len(context_blocks)} files as context ({context_size} chars), {len(skipped)} skipped.")

    if not diff_blocks:
        note = ("✅ Ei katselmoitavaa koodia: muutokset ovat kuvia, generoituja tiedostoja "
                "tai tämän katselmoinnin omia asetuksia.")
        if not dry_run:
            github("POST", f"/repos/{repo}/issues/{number}/comments",
                   {"body": summary_comment([], [], scope_fi, skipped, head_sha, note)})
        return 0

    parts = [
        f"Repository: {repo}",
        f"Pull request #{number}: {pr.get('title') or ''}",
        "Description:\n" + (pr.get("body") or "(none)")[:3000],
        f"Review scope: {scope_en}.",
    ]
    if summaries:
        earlier = "\n\n".join(REVIEWED_SHA.sub("", body).strip()[:4000] for body in summaries[-3:])
        parts.append("Already reported in earlier reviews of this pull request. Do not repeat these "
                     "unless a new change makes them worse:\n" + earlier)
    parts.append("Diff (line numbers of the new file on the left):\n" + "\n".join(diff_blocks))
    if context_blocks:
        parts.append("Full content of the changed files, for context only:\n" + "\n".join(context_blocks))
    user = "\n\n".join(parts)

    if dry_run:
        print(f"--- system prompt ---\n{system_prompt()}\n--- user prompt: {len(user)} chars ---\n{user[:3000]}")
        return 0

    try:
        findings, usage = call_claude(system_prompt(), user)
    except Exception as error:  # API, network or federation failure: tell the owner in the PR
        print(f"Claude API call failed: {error!r}")
        github("POST", f"/repos/{repo}/issues/{number}/comments",
               {"body": f"{MARKER} -->\n⚠️ Claude-katselmointi epäonnistui: {explain_error(error)}"})
        return 1

    print(f"Findings: {len(findings)}. Tokens: input {usage.input_tokens}, output {usage.output_tokens}.")
    post_results(repo, number, head_sha, findings, commentable, scope_fi, skipped)
    return 0


if __name__ == "__main__":
    sys.exit(main())
