"""Digital books: checks uploaded files and turns EPUB and text into safe, simple pages."""
import html
import posixpath
import re
import secrets
import xml.etree.ElementTree as ET
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from library import RuleError

MAX_UPLOAD = 100 * 1024 * 1024
MAX_PART = 20 * 1024 * 1024  # one unpacked chapter or picture
KINDS = {"epub": "EPUB", "pdf": "PDF", "text": "Text"}
IMAGES = {"image/jpeg", "image/png", "image/gif", "image/webp"}


def store(stream, folder, book_id):
    """Save an upload, make sure it opens, and return (file name, kind)."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{book_id}-{secrets.token_hex(8)}"
    path = folder / name
    try:
        with open(path, "wb") as out:
            while chunk := stream.read(1024 * 1024):
                out.write(chunk)
        kind = detect(path)
        if kind != "pdf":
            with open_book(path, kind) as opened:
                opened.contents()
                opened.chapter(0, lambda n: "")
    except (zipfile.BadZipFile, ET.ParseError, KeyError, NotImplementedError, RuntimeError,
            ValueError, EOFError):
        path.unlink(missing_ok=True)
        raise RuleError("This file is damaged or can't be read.") from None
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return name, kind


def detect(path):
    """Go by what is in the file, not by its name."""
    with open(path, "rb") as file:
        start = file.read(1024)
    if not start:
        raise RuleError("Choose a file.")
    if b"%PDF-" in start:
        return "pdf"
    if start.startswith(b"PK"):
        return "epub"
    if b"\0" in start and not start.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise RuleError("Use an EPUB, PDF or plain text file.")
    return "text"


def open_book(path, kind):
    return Epub(path) if kind == "epub" else Text(path)


# --- Plain text ---

HEADING = re.compile(
    r"(?:(?:chapter|part|book|volume|act|scene|canto|letter|sonnet|section)\s+"
    r"(?:\d+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten|the\s\w+)\b.{0,60}"
    r"|prologue|epilogue|introduction|preface|foreword|afterword)\.?", re.I)


class Closing:
    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()


class Text(Closing):
    def __init__(self, path):
        raw = Path(path).read_bytes()
        if len(raw) > MAX_PART:
            raise RuleError("This text file is too large.")
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                text = raw.decode("cp1252", "replace")
        blocks = [b.strip("\n") for b in
                  re.split(r"\n\s*\n", text.replace("\r\n", "\n").replace("\r", "\n"))]
        blocks = [b for b in blocks if b.strip()]
        if not blocks:
            raise RuleError("This file has no text.")
        self.chapters = self._by_heading(blocks) or self._by_length(blocks)

    @staticmethod
    def _by_heading(blocks):
        chapters, found = [["Beginning", []]], False
        for block in blocks:
            if "\n" not in block and HEADING.fullmatch(block.strip()):
                found = True
                chapters.append([block.strip(), []])
            else:
                chapters[-1][1].append(block)
        # A heading with nothing under it, such as in a list of contents, is not a chapter.
        chapters = [c for c in chapters if c[1]]
        return chapters if found and chapters else None

    @staticmethod
    def _by_length(blocks, size=15000):
        parts = [[]]
        for block in blocks:
            if sum(map(len, parts[-1])) > size:
                parts.append([])
            parts[-1].append(block)
        if len(parts) == 1:
            return [["Text", parts[0]]]
        return [[f"Part {n}", part] for n, part in enumerate(parts, 1)]

    def contents(self):
        return {"sizes": [sum(map(len, blocks)) for _, blocks in self.chapters],
                "toc": [{"title": title, "chapter": n, "level": 0}
                        for n, (title, _) in enumerate(self.chapters)]}

    def chapter(self, number, _image_url):
        title, blocks = self.chapters[number]
        out = [f"<h2>{html.escape(title)}</h2>"]
        for block in blocks:
            lines = [line.strip() for line in block.split("\n")]
            # Short lines are verse, so keep the line breaks. Long ones are wrapped prose.
            verse = len(lines) > 1 and sum(map(len, lines)) / len(lines) < 52
            out.append("<p>" + ("<br>" if verse else " ").join(map(html.escape, lines)) + "</p>")
        return "".join(out)


# --- EPUB ---

def _tag(element):
    return element.tag.rpartition("}")[2] if isinstance(element.tag, str) else ""


def _all(root, name):
    return [e for e in root.iter() if _tag(e) == name]


def _text(element):
    return " ".join("".join(element.itertext()).split())


class Epub(Closing):
    def __init__(self, path):
        self.zip = zipfile.ZipFile(path)
        try:
            self._load()
        except BaseException:
            self.close()  # Windows can't delete a file that is still open.
            raise

    def close(self):
        self.zip.close()

    def _load(self):
        names = set(self.zip.namelist())
        if "META-INF/container.xml" not in names:
            raise RuleError("This is a ZIP file, not an EPUB book.")
        if "META-INF/rights.xml" in names or (
                "META-INF/encryption.xml" in names
                and b"xmlenc#aes" in self._read("META-INF/encryption.xml")):
            raise RuleError("This book is copy-protected, so it can't be opened here.")
        container = ET.fromstring(self._read("META-INF/container.xml"))
        self.opf = _all(container, "rootfile")[0].get("full-path")
        package = ET.fromstring(self._read(self.opf))
        base = posixpath.dirname(self.opf)
        self.items = {i.get("id"): (posixpath.normpath(posixpath.join(base, unquote(i.get("href")))),
                                    i.get("media-type"), i.get("properties") or "")
                      for i in _all(package, "item")}
        spine = _all(package, "spine")[0]
        self.ncx = spine.get("toc")
        self.files = [self.items[i.get("idref")][0] for i in _all(spine, "itemref")
                      if i.get("idref") in self.items
                      and self.items[i.get("idref")][0] in names]
        if not self.files:
            raise RuleError("This EPUB has no chapters.")
        self.images = [(name, kind) for name, kind, _ in self.items.values()
                       if kind in IMAGES and name in names]

    def _read(self, name):
        info = self.zip.getinfo(name)
        if info.file_size > MAX_PART:
            raise RuleError("A part of this book is too large.")
        with self.zip.open(info) as file:
            return file.read(MAX_PART)

    def image(self, number):
        name, kind = self.images[number]
        return self._read(name), kind

    def _resolve(self, source, href):
        """Turn a link inside the book into (chapter number, anchor), or None."""
        parts = urlsplit(href)
        if parts.scheme or parts.netloc:
            return None
        name = posixpath.normpath(posixpath.join(posixpath.dirname(source), unquote(parts.path))) \
            if parts.path else source
        return (self.files.index(name), unquote(parts.fragment)) if name in self.files else None

    def contents(self):
        toc = []
        nav = next((name for name, _, props in self.items.values() if "nav" in props.split()), None)
        if nav:
            root = ET.fromstring(self._read(nav))
            for element in _all(root, "nav"):
                kind = next((v for k, v in element.attrib.items() if k.endswith("type")), "toc")
                if kind == "toc":
                    self._from_nav(element, nav, 0, toc)
                    break
        elif self.ncx in self.items:
            source = self.items[self.ncx][0]
            for navmap in _all(ET.fromstring(self._read(source)), "navMap"):
                self._from_ncx(navmap, source, 0, toc)
        if not toc:
            toc = [{"title": f"Section {n + 1}", "chapter": n, "level": 0}
                   for n in range(len(self.files))]
        return {"sizes": [max(1, self.zip.getinfo(name).file_size) for name in self.files],
                "toc": toc[:2000]}

    def _add(self, toc, title, source, href, level):
        target = self._resolve(source, href or "")
        if title and target:
            toc.append({"title": title[:200], "chapter": target[0], "anchor": target[1],
                        "level": min(level, 3)})

    def _from_nav(self, element, source, level, toc):
        for child in element:
            if _tag(child) == "a":
                self._add(toc, _text(child), source, child.get("href"), level)
            elif level < 50:
                self._from_nav(child, source, level + (_tag(child) == "ol" and _tag(element) == "li"),
                               toc)

    def _from_ncx(self, element, source, level, toc):
        for point in element:
            if _tag(point) == "navPoint" and level < 50:
                label = next((_text(e) for e in point if _tag(e) == "navLabel"), "")
                href = next((e.get("src") for e in point if _tag(e) == "content"), "")
                self._add(toc, label, source, href, level)
                self._from_ncx(point, source, level + 1, toc)

    def chapter(self, number, image_url):
        source = self.files[number]
        raw = self._read(source)
        encoding = re.match(rb"<\?xml[^>]*encoding=[\"']([\w-]+)", raw)
        try:
            text = raw.decode(encoding[1].decode() if encoding else "utf-8-sig")
        except (UnicodeDecodeError, LookupError):
            text = raw.decode("utf-8", "replace")
        pictures = {name: n for n, (name, _) in enumerate(self.images)}

        def picture(href):
            name = posixpath.normpath(posixpath.join(posixpath.dirname(source),
                                                     unquote(urlsplit(href).path)))
            return image_url(pictures[name]) if name in pictures else None
        cleaner = Cleaner(lambda href: self._resolve(source, href), picture)
        cleaner.feed(text)
        cleaner.close()
        return cleaner.result()


class Cleaner(HTMLParser):
    """Rebuild a chapter from a short list of harmless tags. Anything else is dropped."""
    KEEP = set("p h1 h2 h3 h4 h5 h6 em strong i b u s small sub sup blockquote q cite ul ol li dl"
               " dt dd pre code div span section article aside figure figcaption table caption"
               " thead tbody tfoot tr th td a abbr".split())
    VOID = {"br", "hr"}
    SKIP = {"script", "style", "head", "title", "iframe", "object", "audio", "video", "form",
            "button", "select", "textarea", "template", "noscript", "math"}

    def __init__(self, resolve, picture):
        super().__init__(convert_charrefs=True)
        self.resolve, self.picture = resolve, picture
        self.out, self.open, self.skipping = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skipping.append(tag)
        if self.skipping:
            return
        attrs = {k: v or "" for k, v in attrs}
        extra = f' id="b-{html.escape(attrs["id"])}"' if attrs.get("id") else ""
        if tag in ("img", "image"):  # image is the picture tag inside SVG covers
            src = self.picture(attrs.get("src") or attrs.get("xlink:href") or attrs.get("href", ""))
            if src:
                self.out.append(f'<img src="{html.escape(src)}" alt="{html.escape(attrs.get("alt", ""))}">')
        elif tag in self.VOID:
            self.out.append(f"<{tag}{extra}>")
        elif tag in self.KEEP:
            if tag == "a":
                extra += self._link(attrs.get("href", ""))
            for name in ("colspan", "rowspan"):
                if attrs.get(name, "").isdecimal():
                    extra += f' {name}="{attrs[name][:3]}"'
            self.out.append(f"<{tag}{extra}>")
            self.open.append(tag)

    def _link(self, href):
        target = self.resolve(href)
        if target:
            return f' href="#" data-chapter="{target[0]}" data-anchor="{html.escape(target[1])}"'
        if urlsplit(href).scheme in ("http", "https"):
            return f' href="{html.escape(href)}" target="_blank" rel="noopener noreferrer"'
        return ""

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_endtag(self, tag):
        if self.skipping:
            if tag in self.skipping:
                del self.skipping[self.skipping.index(tag):]
        elif tag in self.open:
            while True:
                last = self.open.pop()
                self.out.append(f"</{last}>")
                if last == tag:
                    break

    def handle_data(self, data):
        if not self.skipping:
            self.out.append(html.escape(data, quote=False))

    def result(self):
        return "".join(self.out) + "".join(f"</{t}>" for t in reversed(self.open))
