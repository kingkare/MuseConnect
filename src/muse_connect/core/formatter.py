"""Split channel messages and render Telegram HTML or plain-text IM output."""

from __future__ import annotations

import re
from collections.abc import Iterator
from html import escape

from pydantic import AnyHttpUrl, TypeAdapter, ValidationError

from muse_connect.models import ApprovalRequest, ChannelType

PLAIN_TEXT_CHANNELS = frozenset({ChannelType.QQ, ChannelType.QQ_BOT, ChannelType.FEISHU})
_LIMITS = {ChannelType.TELEGRAM: 3800, ChannelType.QQ: 2800, ChannelType.WEB: 8000}
_WIDGET_PLACEHOLDER_RE = re.compile(r"[ \t]*\[\[?\s*hatch_widget:[^\]\r\n]+\]\]?")
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_HTTP_URL = TypeAdapter(AnyHttpUrl)
_FENCE_LINE = re.compile(r"(?m)^( {0,3})(`{3,}|~{3,})([^\r\n]*)(?:\r?\n|$)")
_PROSE_BREAKS = tuple(
    re.compile(pattern)
    for pattern in (r"\n(?:[ \t\r]*\n)+", r"\n", r"[。！？；]|[.!?](?=\s)", r"[ \t]+")
)


def is_http_link(text: str) -> bool:
    """Validate one HTTP(S) link without rewriting its path, query or fragment."""
    if not text.lower().startswith(("https://", "http://")) or not text.isprintable():
        return False
    try:
        url = _HTTP_URL.validate_python(text, strict=True)
    except ValidationError:
        return False
    return url.username is None and url.password is None and url.port != 0


def strip_muse_placeholders(text: str) -> str:
    """Remove Muse internal inline widget placeholders such as [[hatch_widget:...]]."""
    cleaned, count = _WIDGET_PLACEHOLDER_RE.subn("", text)
    if not count:
        return text
    cleaned = _EXCESS_BLANK_LINES_RE.sub("\n\n", cleaned)
    return cleaned.strip()


def _split_prose(text: str, limit: int) -> Iterator[str]:
    start = 0
    while start + limit < len(text):
        end = start + limit
        for pattern in _PROSE_BREAKS:
            candidate = max((m.end() for m in pattern.finditer(text, start, end)), default=start)
            if text[start:candidate].strip():
                end = candidate
                break
        yield text[start:end]
        start = end
    if start < len(text):
        yield text[start:]


def _prose_pieces(text: str, limit: int) -> Iterator[tuple[str, bool]]:
    used = 0
    for chunk in _split_prose(text, limit):
        used += len(chunk)
        yield chunk, used < len(text)


def _split_fence(
    opening: re.Match[str], body: str, closing: str | None, limit: int
) -> Iterator[tuple[str, bool]]:
    indent, marker, info = opening.groups()
    opener = opening[0]
    if not opener.endswith("\n"):
        opener += "\n"
    whole = opener + body
    if closing is None:
        whole += ("\n" if body and not body.endswith("\n") else "") + marker
    else:
        whole += closing
    if len(whole) <= limit:
        yield whole, False
        return

    # Hard cuts can move an inline run of backticks to the start of a line.
    # Use a longer fence (or the other marker) so such runs stay literal.
    other = "~" if marker[0] == "`" else "`"
    markers = [marker[0]] if other == "`" and "`" in info else [marker[0], other]
    safe_markers = [
        char
        * max(
            len(marker) if char == marker[0] else 3,
            max((len(run) + 1 for run in re.findall(f"{char}+", body)), default=3),
        )
        for char in markers
    ]
    fence = safe_markers[0]
    if len(indent) + len(info) + 2 * len(fence) + 3 > limit:
        fence = min(safe_markers, key=len)
    opener = f"{indent}{fence}{info}\n"
    room = limit - len(opener) - len(fence)
    if room < 0 or (body and room < 2):
        raise ValueError("max_len is too small to split this fenced code block")
    if not body:
        yield opener + fence, True

    start = 0
    while start < len(body):
        end = min(start + room, len(body))
        if body[end - 1] != "\n" and (end < len(body) or end - start == room):
            newline = body.rfind("\n", start, end)
            end = newline + 1 if newline >= start else min(end, start + room - 1)
        part = body[start:end]
        yield opener + part + ("" if part.endswith("\n") else "\n") + fence, True
        start = end


def _blocks(text: str) -> Iterator[tuple[re.Match[str] | None, str, str | None]]:
    start = 0
    opening: re.Match[str] | None = None
    for match in _FENCE_LINE.finditer(text):
        _, marker, info = match.groups()
        if opening is None:
            if marker[0] == "`" and "`" in info:
                continue
            yield None, text[start : match.start()], None
            opening = match
        elif marker.startswith(opening[2]) and not info.strip():
            yield opening, text[opening.end() : match.start()], match[0]
            start = match.end()
            opening = None
    if opening is not None:
        yield opening, text[opening.end() :], None
    else:
        yield None, text[start:], None


def split_message(text: str, max_len: int) -> list[str]:
    """Prefer paragraph, line and sentence breaks; reopen split code blocks with their info."""
    if max_len < 1:
        raise ValueError("max_len must be positive")

    chunks: list[str] = []
    pending = ""
    for opening, body, closing in _blocks(text):
        pieces = (
            _prose_pieces(body, max_len)
            if opening is None
            else _split_fence(opening, body, closing, max_len)
        )
        for piece, standalone in pieces:
            if pending and (standalone or len(pending) + len(piece) > max_len):
                chunks.append(pending)
                pending = ""
            if standalone:
                chunks.append(piece)
            else:
                pending += piece
    if pending:
        chunks.append(pending)
    return chunks


def format_for_channel(text: str, channel: ChannelType) -> list[str]:
    cleaned = strip_muse_placeholders(text)
    if not cleaned.strip():
        return []
    if channel == ChannelType.TELEGRAM:
        return split_telegram_markdown(cleaned, limit=_LIMITS[channel])
    if channel in PLAIN_TEXT_CHANNELS:
        plain = markdown_to_plain_text(cleaned)
        if not plain.strip():
            return []
        if channel not in _LIMITS:
            # QQ Bot and Feishu adapters apply their own platform limits when sending.
            return [plain]
        limit = _LIMITS[channel]
        try:
            return split_message(plain, limit)
        except ValueError:
            return list(_split_prose(plain, limit))
    if channel in _LIMITS:
        return split_message(cleaned, _LIMITS[channel])
    # Markdown-capable adapters (DingTalk, Discord) apply their own limits when sending.
    return [cleaned]


_LANGUAGE = re.compile(r"[A-Za-z0-9_+-]+")
_HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+)")
_QUOTE = re.compile(r"^ {0,3}>[ \t]?")
_URL_CHAR = r"[^()<>\s\x00-\x1f\x7f]"
_INLINE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>[^\r\n]+?)(?<!`)(?P=ticks)(?!`)"
    r"|\\(?P<escaped>[\\`*_\[\]~])"
    rf"|\[(?P<label>[^\]\r\n]+)\]\((?P<href>(?i:https?://|tg://)"
    rf"(?:{_URL_CHAR}|\({_URL_CHAR}*\))+)\)"
    r"|(?P<mark>\*+|_+|~+)"
)
_STYLE_TAGS = {"*": ("i",), "_": ("i",), "**": ("b",), "***": ("b", "i"), "~~": ("s",)}
_HTML_CODE = re.compile(r"(<code>[^<]*</code>)")


def _styled(body: str, tags: tuple[str, ...]) -> str:
    # Telegram does not allow emphasis to overlap a code entity.
    start = "".join(f"<{tag}>" for tag in tags)
    end = "".join(f"</{tag}>" for tag in reversed(tags))
    return "".join(
        part if index % 2 else f"{start}{part}{end}"
        for index, part in enumerate(_HTML_CODE.split(body))
        if part
    )


def _telegram_inline(text: str) -> str:
    # An external_link is its own line. Characters such as /_docs_/ belong to
    # the URL, not to Markdown emphasis. Keep the visible and linked URLs identical.
    if is_http_link(text):
        return f'<a href="{escape(text)}">{escape(text, quote=False)}</a>'
    frames: list[tuple[str, list[str]]] = [("", [])]
    start = 0
    for match in _INLINE.finditer(text):
        parts = frames[-1][1]
        parts.append(escape(text[start : match.start()], quote=False))
        start = match.end()
        if (code := match["code"]) is not None:
            parts.append(f"<code>{escape(code, quote=False)}</code>")
        elif (href := match["href"]) is not None:
            label = escape(match["label"], quote=False)
            parts.append(f'<a href="{escape(href)}">{label}</a>')
        elif (literal := match["escaped"]) is not None:
            parts.append(escape(literal, quote=False))
        elif (mark := match["mark"]) in _STYLE_TAGS:
            before = text[match.start() - 1] if match.start() else ""
            after = text[start : start + 1]
            needs_boundary = mark in ("_", "*")
            opens = after and not after.isspace() and (not needs_boundary or not before.isalnum())
            closes = before and not before.isspace() and (not needs_boundary or not after.isalnum())
            if closes and frames[-1][0] == mark:
                frames.pop()
                frames[-1][1].append(_styled("".join(parts), _STYLE_TAGS[mark]))
            elif opens and all(opener != mark for opener, _ in frames):
                frames.append((mark, []))
            else:
                parts.append(mark)
        else:
            parts.append(match[0])
    frames[-1][1].append(escape(text[start:], quote=False))
    while len(frames) > 1:
        mark, parts = frames.pop()
        frames[-1][1].extend((mark, *parts))
    return "".join(frames[0][1])


def _telegram_prose(text: str) -> str:
    rendered: list[str] = []
    quotes: list[str] = []

    def flush_quote() -> None:
        if quotes:
            quote = "".join(quotes)
            content = quote.rstrip("\r\n")
            rendered.append(f"<blockquote>{content}</blockquote>{quote[len(content) :]}")
            quotes.clear()

    for line in text.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        ending = line[len(content) :]
        if prefix := _QUOTE.match(content):
            quotes.append(_telegram_inline(content[prefix.end() :]) + ending)
            continue
        flush_quote()
        if heading := _HEADING.match(content):
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip()
            rendered.append(_styled(_telegram_inline(title), ("b",)) + ending)
        else:
            rendered.append(_telegram_inline(content) + ending)
    flush_quote()
    return "".join(rendered)


def markdown_to_telegram_html(text: str) -> str:
    """Render a Markdown subset using only Telegram's supported HTML tags."""
    rendered = []
    for opening, body, closing in _blocks(text):
        if opening is None:
            rendered.append(_telegram_prose(body))
            continue
        lang = opening[3].strip()
        language = f' class="language-{lang}"' if _LANGUAGE.fullmatch(lang) else ""
        ending = closing[len(closing.rstrip("\r\n")) :] if closing else ""
        rendered.append(f"<pre><code{language}>{escape(body, quote=False)}</code></pre>{ending}")
    return "".join(rendered)


def split_telegram_markdown(text: str, *, limit: int = 3900) -> list[str]:
    """Limit the Markdown source so each chunk can also be sent verbatim on an HTML retry."""
    if limit < 1:
        raise ValueError("limit must be positive")
    try:
        return split_message(text, limit)
    except ValueError:
        # An overlong fence marker/info line can take up the entire budget by itself.
        return list(_split_prose(text, limit))


def split_telegram_html(text: str, *, limit: int = 3900) -> list[str]:
    """Render each Markdown chunk independently to keep tags and entities intact."""
    return [
        markdown_to_telegram_html(chunk) for chunk in split_telegram_markdown(text, limit=limit)
    ]


def telegram_approval_text(approval: ApprovalRequest) -> str:
    title = " ".join(approval.title.splitlines()).strip() or "Muse 人工审批"
    return "\n\n".join(filter(None, (f"### {title}", approval.description)))


_HRULE = re.compile(r"^ {0,3}(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,})$")
_TASK_ITEM = re.compile(r"^(?P<indent>[ \t]*)[-*+][ \t]+\[(?P<state>[ xX])\][ \t]+(?P<item>.+)$")
_BULLET_ITEM = re.compile(r"^(?P<indent>[ \t]*)[-*+][ \t]+(?P<item>.+)$")
_TABLE_SEP = re.compile(
    r"^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*(?:\|[ \t]*:?-{2,}:?[ \t]*)+\|?[ \t]*$"
    r"|^[ \t]*\|[ \t]*:?-{2,}:?[ \t]*\|[ \t]*$"
)
_PLAIN_STYLE_MARKS = frozenset({"*", "**", "***", "_", "__", "___", "~~"})
_PLAIN_INLINE = re.compile(
    r"(?<!`)(?P<ticks>`+)(?!`)(?P<code>[^\r\n]+?)(?<!`)(?P=ticks)(?!`)"
    r"|\\(?P<escaped>[\\`*_\[\]~#>|-])"
    rf"|(?P<bang>!?)\[(?P<label>[^\]\r\n]*)\]\((?P<href>(?i:https?://|tg://|sandbox://)"
    rf"(?:{_URL_CHAR}|\({_URL_CHAR}*\))+)\)"
    r"|(?P<url>(?i:https?://|tg://)(?:[A-Za-z0-9\-.:/?#@!$&'()+,;=%]"
    r"|[*_~]+(?=[A-Za-z0-9\-.:/?#@!$&'+,;=%]))+)"
    r"|(?P<br>(?i:<br\s*/?>))"
    r"|(?P<mark>\*+|_+|~+)"
)


def _is_ascii_alnum(char: str) -> bool:
    return bool(char) and char.isascii() and char.isalnum()


def _plain_inline(text: str, *, br_replacement: str = "\n") -> str:
    frames: list[tuple[str, list[str]]] = [("", [])]
    start = 0
    for match in _PLAIN_INLINE.finditer(text):
        parts = frames[-1][1]
        parts.append(text[start : match.start()])
        start = match.end()
        if (code := match["code"]) is not None:
            if len(code) >= 2 and code[0] == " " and code[-1] == " " and code.strip(" "):
                code = code[1:-1]
            parts.append(code)
        elif (href := match["href"]) is not None:
            rendered_label = _plain_inline(match["label"], br_replacement=br_replacement).strip()
            is_image = match["bang"] == "!"
            if href.lower().startswith("sandbox://"):
                if is_image:
                    if rendered_label:
                        parts.append(f"[图片：{rendered_label}]")
                elif rendered_label:
                    parts.append(rendered_label)
            elif is_image:
                parts.append(f"[图片：{rendered_label}] ({href})" if rendered_label else f"[图片] {href}")
            elif not rendered_label or rendered_label == href:
                parts.append(href)
            else:
                parts.append(f"{rendered_label} ({href})")
        elif (url := match["url"]) is not None:
            parts.append(url)
        elif (literal := match["escaped"]) is not None:
            parts.append(literal)
        elif match["br"] is not None:
            parts.append(br_replacement)
        elif (mark := match["mark"]) in _PLAIN_STYLE_MARKS:
            before = text[match.start() - 1] if match.start() else ""
            after = text[start : start + 1]
            if mark[0] == "_":
                opens = bool(after) and not after.isspace() and not before.isalnum()
                closes = bool(before) and not before.isspace() and not after.isalnum()
            elif mark == "*":
                opens = bool(after) and not after.isspace() and not _is_ascii_alnum(before)
                closes = bool(before) and not before.isspace() and not _is_ascii_alnum(after)
            else:
                opens = bool(after) and not after.isspace()
                closes = bool(before) and not before.isspace()
            if closes and frames[-1][0] == mark:
                frames.pop()
                frames[-1][1].append("".join(parts))
            elif (
                closes
                and len(frames) >= 3
                and mark == frames[-1][0] + frames[-2][0]
            ):
                inner = "".join(frames.pop()[1])
                frames[-1][1].append(inner)
                outer = "".join(frames.pop()[1])
                frames[-1][1].append(outer)
            elif opens and all(opener != mark for opener, _ in frames):
                frames.append((mark, []))
            else:
                parts.append(mark)
        else:
            parts.append(match[0])
    frames[-1][1].append(text[start:])
    while len(frames) > 1:
        mark, parts = frames.pop()
        frames[-1][1].extend((mark, *parts))
    return "".join(frames[0][1])


def _split_table_row(line: str) -> list[str] | None:
    stripped = line.strip()
    if "|" not in stripped:
        return None
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|") and not stripped.endswith(r"\|"):
        stripped = stripped[:-1]
    cells = re.split(r"(?<!\\)\|", stripped)
    return [cell.replace(r"\|", "|").strip() for cell in cells]


def _render_table(headers: list[str], rows: list[list[str]], ending: str) -> str:
    clean_headers = [_plain_inline(cell, br_replacement=" / ").strip() for cell in headers]
    if not rows:
        header_line = " · ".join(cell for cell in clean_headers if cell)
        return f"{header_line}{ending}" if header_line else ""
    out_lines: list[str] = []
    for row in rows:
        clean_cells = [_plain_inline(cell, br_replacement=" / ").strip() for cell in row]
        if not any(clean_cells):
            continue
        if len(clean_cells) == len(clean_headers) and all(clean_headers):
            pairs = [
                f"{head}：{value}"
                for head, value in zip(clean_headers, clean_cells, strict=True)
                if value
            ]
            out_lines.append("• " + " · ".join(pairs))
        else:
            out_lines.append("• " + " · ".join(value for value in clean_cells if value))
    return ("\n".join(out_lines) + ending) if out_lines else ""


def _plain_prose(text: str) -> str:
    lines = text.splitlines(keepends=True)
    rendered: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        line = lines[index]
        content = line.rstrip("\r\n")
        ending = line[len(content) :]

        if index + 1 < total and _TABLE_SEP.match(lines[index + 1].rstrip("\r\n")):
            headers = _split_table_row(content)
            if headers is not None and any(headers):
                last_ending = lines[index + 1][len(lines[index + 1].rstrip("\r\n")) :]
                rows: list[list[str]] = []
                index += 2
                while index < total:
                    row_line = lines[index]
                    row_content = row_line.rstrip("\r\n")
                    if not row_content.strip() or "|" not in row_content:
                        break
                    if _TABLE_SEP.match(row_content):
                        last_ending = row_line[len(row_content) :]
                        index += 1
                        continue
                    parsed_row = _split_table_row(row_content)
                    if parsed_row is None:
                        break
                    rows.append(parsed_row)
                    last_ending = row_line[len(row_content) :]
                    index += 1
                rendered.append(_render_table(headers, rows, last_ending))
                continue

        if _HRULE.match(content):
            rendered.append("────────" + ending)
        elif _QUOTE.match(content):
            depth = 0
            rest = content
            while quote_match := _QUOTE.match(rest):
                depth += 1
                rest = rest[quote_match.end() :]
            inner = _plain_inline(rest)
            prefix = "▎ " * depth
            rendered.append((f"{prefix}{inner}" if inner else prefix.rstrip()) + ending)
        elif heading := _HEADING.match(content):
            title = _plain_inline(re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip()).strip()
            if title:
                if not (title.startswith("【") and title.endswith("】")):
                    title = f"【{title}】"
                rendered.append(title + ending)
            else:
                rendered.append(ending)
        elif task := _TASK_ITEM.match(content):
            marker = "☑" if task["state"].lower() == "x" else "☐"
            rendered.append(f"{task['indent']}{marker} {_plain_inline(task['item'])}{ending}")
        elif bullet := _BULLET_ITEM.match(content):
            rendered.append(f"{bullet['indent']}• {_plain_inline(bullet['item'])}{ending}")
        else:
            rendered.append(_plain_inline(content) + ending)
        index += 1
    return "".join(rendered)


def markdown_to_plain_text(text: str) -> str:
    """Convert Markdown to clean plain text for IMs that do not render Markdown."""
    cleaned = strip_muse_placeholders(text)
    if not cleaned:
        return ""
    rendered: list[str] = []
    for opening, body, closing in _blocks(cleaned):
        if opening is None:
            rendered.append(_plain_prose(body))
            continue
        info = opening[3].strip()
        lang_match = _LANGUAGE.match(info)
        lang = lang_match[0] if lang_match else ""
        ending = closing[len(closing.rstrip("\r\n")) :] if closing else ""
        code = body.rstrip("\r\n")
        if not code:
            rendered.append(ending)
        elif lang:
            rendered.append(f"[{lang}]\n{code}{ending}")
        else:
            rendered.append(f"{code}{ending}")
    result = _EXCESS_BLANK_LINES_RE.sub("\n\n", "".join(rendered).replace("\r\n", "\n"))
    return result.strip()
