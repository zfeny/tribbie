"""Convert the Markdown subset LLMs usually emit into Telegram Bot API HTML (parse_mode=HTML).

Everything is HTML-escaped first, then a small set of constructs is turned into the tags
Telegram supports. Every tag is produced by a single regex match, so output is always balanced.
"""

from __future__ import annotations

import html
import re

_FENCE_RE = re.compile(r"```([\w+-]*)[ \t]*\n(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)")
_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
_ITALIC_RE = re.compile(r"(?<![\w*])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\w*])")
_STRIKE_RE = re.compile(r"~~(?=\S)(.+?)(?<=\S)~~")
_HEADING_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*#*[ \t]*$", re.MULTILINE)
_BULLET_RE = re.compile(r"^([ \t]*)[-*+][ \t]+", re.MULTILINE)
_QUOTE_PREFIX = "&gt; "


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _blockquotes(text: str) -> str:
    out: list[str] = []
    quote: list[str] = []
    for line in text.split("\n"):
        if line.startswith(_QUOTE_PREFIX) or line == "&gt;":
            quote.append(line[len(_QUOTE_PREFIX):])
            continue
        if quote:
            out.append("<blockquote>" + "\n".join(quote) + "</blockquote>")
            quote = []
        out.append(line)
    if quote:
        out.append("<blockquote>" + "\n".join(quote) + "</blockquote>")
    return "\n".join(out)


def md_to_tg_html(text: str) -> str:
    stash: list[str] = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return f"\x00{len(stash) - 1}\x00"

    def fence(m: re.Match[str]) -> str:
        lang, body = m.group(1), _esc(m.group(2).rstrip("\n"))
        if lang:
            return keep(f'<pre><code class="language-{lang}">{body}</code></pre>')
        return keep(f"<pre>{body}</pre>")

    text = _FENCE_RE.sub(fence, text)
    text = _INLINE_CODE_RE.sub(lambda m: keep(f"<code>{_esc(m.group(1))}</code>"), text)
    text = _esc(text)

    def link(m: re.Match[str]) -> str:
        href = m.group(2).replace('"', "&quot;")
        return keep(f'<a href="{href}">{m.group(1)}</a>')

    text = _LINK_RE.sub(link, text)
    text = _HEADING_RE.sub(r"<b>\1</b>", text)
    text = _BULLET_RE.sub(r"\1• ", text)
    text = _BOLD_RE.sub(r"<b>\1</b>", text)
    text = _ITALIC_RE.sub(r"<i>\1</i>", text)
    text = _STRIKE_RE.sub(r"<s>\1</s>", text)
    text = _blockquotes(text)

    while "\x00" in text:
        text = re.sub(r"\x00(\d+)\x00", lambda m: stash[int(m.group(1))], text)
    return text
