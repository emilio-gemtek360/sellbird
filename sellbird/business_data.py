"""Your own business data: what the owner knows that their website doesn't say.

``sellbird train <url>`` learns from a website. Owners know far more: case
studies and results, what customers ask, price sheets, testimonials, how they
talk. This module turns their own files and notes into one skill file,
``skills/business_data.md``, that the Writer and the reply Handler read with
every email (``brain.load_skills_for_agent``).

The flow, the same from the dashboard (Your company) and ``sellbird learn``:

1. ``extract_text`` reads each file (text, Markdown, CSV, JSON, HTML, PDF,
   Word .docx), and ``read_links`` reads each web page the owner links (their
   own site, a case-study page), one page per link, public addresses only.
2. ``draft_from`` asks the brain to keep only facts an email can use, under
   fixed headings, and to leave out customers' names and contact details.
   ``scrub`` then removes any email address or phone number it missed.
3. The draft waits in ``data/business_data_draft.md``. Nothing uses it until
   the owner approves it (``approve``), possibly after editing it.

The approved file is gitignored: it is the owner's business, not Sellbird's.
"""

from __future__ import annotations

import io
import json
import logging
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from xml.etree import ElementTree

from sellbird.textio import read_user_text
from sellbird.untrusted import UNTRUSTED_RULE, fence
from sellbird.workspace_home import current_home

logger = logging.getLogger("sellbird.business_data")

SKILL_NAME = "business_data"
SUPPORTED = (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".html", ".htm", ".pdf", ".docx")
MAX_FILE_BYTES = 15 * 1024 * 1024     # one upload
MAX_FILES = 25
MAX_LINKS = 10
MAX_PAGE_BYTES = 3 * 1024 * 1024
MAX_SOURCE_CHARS = 40_000             # read from any one file
MAX_TOTAL_CHARS = 120_000             # sent to the brain in one go
MAX_APPROVED_CHARS = 20_000           # the skill file every email prompt carries
DRAFT_TIMEOUT = 600.0

EMPTY = "Nothing in your documents yet."

DRAFT_PROMPT = """You help a business owner teach their sales assistant about their business.
The assistant writes short cold emails and answers replies. Below are the owner's
own documents, web pages and notes. {rule}

Write ONE Markdown file the assistant will read before every email, with exactly
these sections, in this order:

# Your business data

## Results we can point to
Concrete outcomes for past customers: what was done, for what kind of customer,
and the result with its numbers, time frame and context.

## Proof points
Short facts that build trust: years in business, how many customers, awards,
guarantees, certifications, what makes the business different.

## What customers ask, and our answers
Common questions and objections, each with the owner's answer.

## Pricing and terms
Prices, packages, payment or financing terms, contract length, exactly as stated.

## How we talk
The owner's voice: words and phrases they use, words they avoid, how formal they are.

## Never say
Claims the documents say not to make, and promises that would be untrue.

Rules:
- Only facts the documents state. Never invent or round up a number. If a result
  is described as past or not typical, say so next to it.
- Leave out every customer's and employee's name, email address, phone number and
  street address. Describe customers by kind and place instead ("a family-owned
  jewelry store in Ohio"). The business's own name is fine.
- Leave out passwords, account numbers and anything that looks like a secret.
- Bullet points, one fact each. Under 900 words in all.
- A section with nothing in the documents gets one line: "{empty}"
{existing}
The documents:

{sources}

Answer with the Markdown file only."""

EXISTING_NOTE = """
The owner already approved the file below. Keep what is still true, add what the
new documents say, and drop nothing unless a new document contradicts it:

{existing}
"""


class UnreadableFile(ValueError):
    """A file Sellbird can't read, with a reason the owner can act on."""


# ── Reading files ──────────────────────────────────────────────────────


def extract_text(name: str, data: bytes) -> str:
    """The text of one uploaded file, or UnreadableFile saying why not."""
    suffix = Path(name).suffix.lower()
    if suffix not in SUPPORTED:
        raise UnreadableFile(
            f"{Path(name).name}: Sellbird reads {', '.join(s.lstrip('.') for s in SUPPORTED)} files")
    if len(data) > MAX_FILE_BYTES:
        raise UnreadableFile(f"{Path(name).name}: over {MAX_FILE_BYTES // (1024 * 1024)} MB")
    try:
        if suffix == ".pdf":
            text = _pdf_text(data)
        elif suffix == ".docx":
            text = _docx_text(data)
        elif suffix in (".html", ".htm"):
            text = _html_text(_decode(data))
        else:
            text = _decode(data)
    except UnreadableFile:
        raise
    except Exception as e:  # a damaged file must not stop the others
        raise UnreadableFile(f"{Path(name).name}: couldn't be read ({type(e).__name__})") from e
    text = _tidy(text)
    if not text:
        raise UnreadableFile(f"{Path(name).name}: no text in it (a scan needs OCR first)")
    return text[:MAX_SOURCE_CHARS]


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1252", errors="replace")


def _tidy(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t]+", " ", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader
    except ImportError as e:  # an install from before pypdf was a dependency
        raise UnreadableFile("PDFs need pypdf: run pip install -e . again") from e
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        try:
            reader.decrypt("")
        except Exception as e:
            raise UnreadableFile("password-protected PDF") from e
    out, total = [], 0
    for page in reader.pages:
        page_text = page.extract_text() or ""
        out.append(page_text)
        total += len(page_text)
        if total > MAX_SOURCE_CHARS:
            break
    return "\n\n".join(out)


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_text(data: bytes) -> str:
    """Paragraph text of a Word file, table cells included. No dependency:
    a .docx is a zip with the body in word/document.xml."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        info = z.getinfo("word/document.xml")
        if info.file_size > MAX_FILE_BYTES * 4:
            raise UnreadableFile("Word file too large once unpacked")
        root = ElementTree.fromstring(z.read(info))
    lines = []
    for para in root.iter(f"{_W}p"):
        text = "".join(t.text or "" for t in para.iter(f"{_W}t"))
        if text.strip():
            lines.append(text)
    return "\n".join(lines)


def _html_text(html: str) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    return soup.get_text("\n")


def collect_paths(paths) -> list[Path]:
    """The readable files among ``paths``, folders searched (hidden files and
    folders skipped), in a stable order."""
    found: list[Path] = []
    for p in map(Path, paths):
        if p.is_dir():
            for f in sorted(p.rglob("*")):
                rel = f.relative_to(p).parts
                if f.is_file() and f.suffix.lower() in SUPPORTED and not any(x.startswith(".") for x in rel):
                    found.append(f)
        elif p.is_file():
            found.append(p)
    return found


async def read_links(urls) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """One page per link: (sources, read, skipped). Only http(s) addresses on
    the public internet (``public_http``); a PDF link is read as a PDF."""
    from urllib.parse import urlparse

    from sellbird.public_http import public_http_client

    sources, read, skipped = [], [], []
    wanted = []
    for raw in urls or []:
        url = str(raw or "").strip()
        if not url:
            continue
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        if not urlparse(url).hostname:
            skipped.append(f"{raw}: not a web address")
            continue
        if url not in wanted:
            wanted.append(url)
    if len(wanted) > MAX_LINKS:
        skipped.append(f"only the first {MAX_LINKS} links were read")
        wanted = wanted[:MAX_LINKS]
    if not wanted:
        return sources, read, skipped
    async with public_http_client(timeout=20, headers={"User-Agent": "Mozilla/5.0 (compatible; Sellbird)"}) as client:
        for url in wanted:
            try:
                resp = await client.get(url)
                resp.raise_for_status()
                data = resp.content[:MAX_PAGE_BYTES]
                kind = resp.headers.get("content-type", "").lower()
                name = "page.pdf" if "pdf" in kind or url.lower().endswith(".pdf") else (
                    "page.txt" if kind.startswith("text/plain") else "page.html")
                sources.append((url, extract_text(name, data)))
                read.append(url)
            except UnreadableFile as e:
                skipped.append(f"{url}: {str(e).split(': ', 1)[-1]}")
            except Exception as e:
                skipped.append(f"{url}: couldn't open it ({type(e).__name__})")
    return sources, read, skipped


# ── Drafting ───────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?<![\w$])(?:\+?\d{1,3}[\s.-]?)?(?:\(\d{2,4}\)|\d{2,4})[\s.-]\d{3,4}[\s.-]\d{3,4}(?!\w)")


def scrub(text: str) -> str:
    """Email addresses and phone numbers out, whatever the model kept."""
    text = _EMAIL_RE.sub("[email removed]", text)
    return _PHONE_RE.sub("[phone removed]", text)


def build_prompt(sources: list[tuple[str, str]], existing: str = "") -> str:
    blocks, total = [], 0
    for name, text in sources:
        room = MAX_TOTAL_CHARS - total
        if room <= 0:
            break
        chunk = text[:room]
        total += len(chunk)
        blocks.append(fence(chunk, f"owner file {name}"))
    extra = EXISTING_NOTE.format(existing=fence(existing, "approved business data")) if existing.strip() else ""
    return DRAFT_PROMPT.format(rule=UNTRUSTED_RULE, empty=EMPTY, existing=extra,
                               sources="\n\n".join(blocks))


async def draft_from(brain, sources: list[tuple[str, str]], existing: str = "") -> str:
    """A reviewed-before-use draft from the owner's files and notes, or ""
    when the brain gave nothing back."""
    if not sources:
        return ""
    answer = await brain.think(build_prompt(sources, existing), session_id="sellbird-business-data",
                               agent="writer", task="learn_business_data", timeout=DRAFT_TIMEOUT)
    text = _unwrap(answer or "")
    if not text:
        return ""
    if not text.startswith("# "):
        text = "# Your business data\n\n" + text
    return scrub(text)[:MAX_APPROVED_CHARS]


def _unwrap(answer: str) -> str:
    """The model's Markdown without a ``` fence around it."""
    text = answer.strip()
    m = re.match(r"^```(?:markdown|md)?\s*\n(.*)\n```$", text, re.DOTALL)
    return (m.group(1) if m else text).strip()


# ── Draft and approved files ──────────────────────────────────────────


def skill_path() -> Path:
    return current_home().skills_dir / f"{SKILL_NAME}.md"


def draft_path() -> Path:
    return current_home().data_dir / "business_data_draft.md"


def _sources_path() -> Path:
    return current_home().data_dir / "business_data_sources.json"


def _read(path: Path) -> str:
    try:
        return read_user_text(path)
    except OSError:
        return ""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def save_draft(text: str, sources: list[str]) -> None:
    _write(draft_path(), text)
    _write(_sources_path(), json.dumps({"files": sources[:MAX_FILES * 2],
                                        "at": datetime.now(timezone.utc).isoformat()}))


def discard_draft() -> None:
    draft_path().unlink(missing_ok=True)


def approve(text: str) -> str:
    """Use ``text`` (the draft as the owner edited it) for every email from
    now on. Keeps the previous version as .bak. Returns what was saved."""
    clean = scrub(str(text or "").replace("\r\n", "\n").strip())[:MAX_APPROVED_CHARS]
    if not clean:
        raise ValueError("there's nothing to use")
    if not clean.startswith("# "):
        clean = "# Your business data\n\n" + clean
    path = skill_path()
    old = _read(path)
    if old:
        _write(path.with_name(path.name + ".bak"), old)
    _write(path, clean + "\n")
    discard_draft()
    return clean


def forget() -> bool:
    """Stop using the approved file (kept as .bak). True if there was one."""
    path = skill_path()
    old = _read(path)
    if not old:
        return False
    _write(path.with_name(path.name + ".bak"), old)
    path.unlink(missing_ok=True)
    return True


def status() -> dict:
    """What the Your company card shows."""
    sources = {}
    raw = _read(_sources_path())
    if raw:
        try:
            sources = json.loads(raw)
        except ValueError:
            sources = {}
    return {"approved": _read(skill_path()), "draft": _read(draft_path()),
            "sources": sources.get("files", []), "drafted_at": sources.get("at", ""),
            "supported": list(SUPPORTED), "max_files": MAX_FILES, "max_links": MAX_LINKS,
            "max_file_mb": MAX_FILE_BYTES // (1024 * 1024)}


async def learn(brain, files: list[tuple[str, bytes]], notes: str = "", links=()) -> dict:
    """Read ``files`` (name, bytes), ``links`` and ``notes``, draft from them,
    save the draft. Returns {"draft", "read": [names], "skipped": [reasons]}."""
    sources, read, skipped = [], [], []
    for name, data in files[:MAX_FILES]:
        try:
            sources.append((Path(name).name, extract_text(name, data)))
            read.append(Path(name).name)
        except UnreadableFile as e:
            skipped.append(str(e))
    if len(files) > MAX_FILES:
        skipped.append(f"only the first {MAX_FILES} files were read")
    if links:
        page_sources, page_read, page_skipped = await read_links(links)
        sources += page_sources
        read += page_read
        skipped += page_skipped
    notes = _tidy(str(notes or ""))[:MAX_SOURCE_CHARS]
    if notes:
        sources.append(("notes", notes))
        read.append("your notes")
    if not sources:
        return {"draft": "", "read": read, "skipped": skipped}
    draft = await draft_from(brain, sources, existing=_read(skill_path()))
    if draft:
        save_draft(draft, read)
    return {"draft": draft, "read": read, "skipped": skipped}
