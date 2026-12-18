"""The Privacy Policy and Terms of Service pages (/privacy, /terms). Their text
is in webapp/legal.py (with the LEGAL_* settings filled in); here it's turned
from Markdown into HTML."""

from __future__ import annotations

import re as _re

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from webapp.common import templates

router = APIRouter()


def _joined_lines(text: str) -> list[str]:
    """Lines with wrapped ones joined: a line that continues a list item or a
    paragraph (no heading, list marker or blank line before it) is added to
    the line before, as Markdown does."""
    lines: list[str] = []
    for line in text.split("\n"):
        starts_block = (not line.strip() or line.startswith("#") or line.startswith("- ")
                        or _re.match(r"^\d+\. ", line))
        if not starts_block and lines and lines[-1].strip() and not lines[-1].startswith("#"):
            lines[-1] += " " + line.strip()
        else:
            lines.append(line)
    return lines


def _simple_md_to_html(text: str) -> str:
    """Minimal markdown → HTML: headers, bold, code, links, lists, paragraphs."""
    out = []
    in_list = None  # None, "ul", or "ol"
    for line in _joined_lines(text):
        # Bold, inline code
        line = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", line)
        line = _re.sub(r"`([^`]+)`", r"<code>\1</code>", line)
        # Inline links [text](url)
        line = _re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2" class="text-discord hover:underline">\1</a>', line)
        # H3
        if line.startswith("### "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h3 class="text-lg font-semibold text-white mt-6 mb-2">{line[4:]}</h3>')
        # H2
        elif line.startswith("## "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h2 class="text-xl font-semibold text-white mt-8 mb-3">{line[3:]}</h2>')
        # H1
        elif line.startswith("# "):
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<h1 class="text-2xl font-bold text-white mt-6 mb-4">{line[2:]}</h1>')
        # Unordered list
        elif line.startswith("- "):
            if in_list != "ul":
                if in_list:
                    out.append(f"</{in_list}>")
                out.append('<ul class="list-disc pl-5 space-y-1 text-text-2 mb-3">')
                in_list = "ul"
            out.append(f"<li>{line[2:]}</li>")
        # Numbered list
        elif _re.match(r"^\d+\. ", line):
            if in_list != "ol":
                if in_list:
                    out.append(f"</{in_list}>")
                out.append('<ol class="list-decimal pl-5 space-y-1 text-text-2 mb-3">')
                in_list = "ol"
            list_text = _re.sub(r"^\d+\. ", "", line)
            out.append(f"<li>{list_text}</li>")
        # Empty line
        elif line.strip() == "":
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
        # Paragraph
        else:
            if in_list:
                out.append(f"</{in_list}>")
                in_list = None
            out.append(f'<p class="text-text-2 mb-3">{line}</p>')
    if in_list:
        out.append(f"</{in_list}>")
    return "\n".join(out)


@router.get("/privacy", response_class=HTMLResponse)
async def privacy_page(request: Request):
    from webapp.legal import privacy_policy
    return templates.TemplateResponse(request, "privacy.html", {
        "title": "Privacy Policy",
        "content_html": _simple_md_to_html(privacy_policy()),
    })


@router.get("/terms", response_class=HTMLResponse)
async def terms_page(request: Request):
    from webapp.legal import terms_of_service
    return templates.TemplateResponse(request, "terms.html", {
        "title": "Terms of Service",
        "content_html": _simple_md_to_html(terms_of_service()),
    })
