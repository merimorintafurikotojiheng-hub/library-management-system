"use strict";
// The in-app reader. EPUB and text arrive as clean HTML, one chapter at a time, and are laid
// out in columns the size of the screen. PDF pages are drawn by pdf.js.
const $ = (id) => document.getElementById(id);
const { base, csrf, kind, static: pdfFiles, place: savedPlace } = document.body.dataset;
const page = $("page"), message = $("message");
let size = Number(document.body.dataset.size), theme = document.body.dataset.theme;
let toc = [], marks = [], book, busy = false;

function stop(text) { message.textContent = text; page.hidden = true; }

async function ask(url, form) {
  const options = {};
  if (form) { options.method = "POST"; options.body = new URLSearchParams({ csrf, ...form }); }
  const answer = await fetch(url, options);
  // Signed out, or the membership ended: load the page again to show the right screen.
  if (answer.status === 402 || answer.redirected) { location.reload(); return new Promise(() => {}); }
  if (!answer.ok) throw new Error(`The library answered with error ${answer.status}.`);
  return answer.status === 204 ? null : answer.json();
}

// --- EPUB and text ---

const textBook = {
  chapter: 0, pages: 1, at: 0, sizes: [], before: [], total: 1,
  async open(data) {
    this.sizes = data.sizes;
    let sum = 0;
    this.before = this.sizes.map((n) => (sum += n) - n);
    this.total = sum;
    this.text = document.createElement("div");
    this.text.id = "text";
    page.append(this.text);
    // Focusing a link on a later page scrolls the box. Turn to that page instead.
    page.addEventListener("scroll", () => {
      const moved = Math.round(page.scrollLeft / this.step);
      page.scrollLeft = 0;
      if (moved) { this.at = Math.min(this.pages - 1, this.at + moved); this.show(); update(); }
    });
    this.text.addEventListener("click", (event) => {
      const link = event.target.closest("a[data-chapter]");
      if (!link) return;
      event.preventDefault();
      go(() => this.load(Number(link.dataset.chapter), 0, link.dataset.anchor));
    });
    await this.goTo(savedPlace || "0:0");
  },
  async goTo(place) {
    const [chapter, part] = place.split(":").map(Number);
    await this.load(Math.min(chapter, this.sizes.length - 1), part || 0);
  },
  async load(chapter, part, anchor) {
    const data = await ask(`${base}/chapter/${chapter}`);
    this.text.innerHTML = data.html;  // cleaned by the server, see digital.py
    this.chapter = chapter;
    await Promise.all([...this.text.querySelectorAll("img")].map((img) => img.decode().catch(() => {})));
    this.lay(part);
    const target = anchor && document.getElementById(`b-${anchor}`);
    if (target) {
      const shift = target.getBoundingClientRect().left - this.text.getBoundingClientRect().left;
      this.at = Math.max(0, Math.min(this.pages - 1, Math.floor((shift + 1) / this.step)));
      this.show();
    }
  },
  lay(part) {
    this.text.style.fontSize = `${size}px`;
    this.text.style.transform = "none";
    this.text.style.columnWidth = `${page.clientWidth}px`;
    this.step = page.clientWidth + 40;
    this.pages = Math.max(1, Math.round((this.text.scrollWidth + 40) / this.step));
    this.at = Math.min(this.pages - 1, Math.floor(part * this.pages + 0.001));
    this.show();
  },
  show() { this.text.style.transform = `translateX(${-this.at * this.step}px)`; },
  relay() { this.lay(this.at / this.pages); },
  async turn(by) {
    const at = this.at + by;
    if (at >= 0 && at < this.pages) { this.at = at; this.show(); }
    else if (at < 0 && this.chapter > 0) await this.load(this.chapter - 1, 1);
    else if (at >= this.pages && this.chapter < this.sizes.length - 1) await this.load(this.chapter + 1, 0);
  },
  first() { return this.chapter === 0 && this.at === 0; },
  last() { return this.chapter === this.sizes.length - 1 && this.at === this.pages - 1; },
  place() { return `${this.chapter}:${(Math.floor((this.at / this.pages) * 1e4) / 1e4)}`; },
  percent() {
    if (this.last()) return 100;
    const read = this.before[this.chapter] + this.sizes[this.chapter] * ((this.at + 1) / this.pages);
    return Math.min(99, (read / this.total) * 100);
  },
  here(place) {
    const [chapter, part] = place.split(":").map(Number);
    return chapter === this.chapter && Math.min(this.pages - 1, Math.floor((part || 0) * this.pages + 0.001)) === this.at;
  },
  tocHere(entry) { return entry.chapter === this.chapter; },
  tocGo(entry) { return this.load(entry.chapter, 0, entry.anchor); },
  label() {
    const title = toc.filter((t) => t.chapter <= this.chapter).pop();
    return `${title ? title.title : `Section ${this.chapter + 1}`}, page ${this.at + 1}`;
  },
  where() { return `Page ${this.at + 1} of ${this.pages} in chapter ${this.chapter + 1} of ${this.sizes.length}`; },
};

// --- PDF ---

const pdfBook = {
  number: 1,
  async open() {
    const pdfjs = await import(`${pdfFiles}pdf.min.mjs`);
    pdfjs.GlobalWorkerOptions.workerSrc = `${pdfFiles}pdf.worker.min.mjs`;
    this.doc = await pdfjs.getDocument({
      url: `${base}/file`, isEvalSupported: false, enableXfa: false,
      cMapUrl: `${pdfFiles}cmaps/`, cMapPacked: true, standardFontDataUrl: `${pdfFiles}standard_fonts/`,
    }).promise;
    const list = async (items, level) => {
      for (const item of items || []) {
        try {
          const dest = typeof item.dest === "string" ? await this.doc.getDestination(item.dest) : item.dest;
          const page = typeof dest[0] === "number" ? dest[0] : await this.doc.getPageIndex(dest[0]);
          toc.push({ title: item.title, page: page + 1, level: Math.min(level, 3) });
        } catch { /* An entry that leads nowhere is left out. */ }
        await list(item.items, level + 1);
      }
    };
    await list(await this.doc.getOutline(), 0);
    if (!toc.length) for (let n = 1; n <= this.doc.numPages; n++) toc.push({ title: `Page ${n}`, page: n, level: 0 });
    await this.goTo(savedPlace || "1");
  },
  async goTo(place) {
    this.number = Math.max(1, Math.min(this.doc.numPages, parseInt(place, 10)));
    await this.relay();
    page.scrollTop = 0;
  },
  async relay() {
    const sheet = await this.doc.getPage(this.number);
    const plain = sheet.getViewport({ scale: 1 });
    const fit = Math.min(page.clientWidth - 32, 820) / plain.width;
    const view = sheet.getViewport({ scale: fit * (size / 19) });
    const sharp = Math.min(window.devicePixelRatio || 1, 3);
    const canvas = document.createElement("canvas");
    canvas.width = Math.floor(view.width * sharp);
    canvas.height = Math.floor(view.height * sharp);
    canvas.style.width = `${view.width}px`;
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", `Page ${this.number}`);
    await sheet.render({ canvasContext: canvas.getContext("2d"), viewport: view, transform: [sharp, 0, 0, sharp, 0, 0] }).promise;
    page.replaceChildren(canvas);
    // A page wider than the screen is moved with the finger, so swiping does not turn it.
    page.style.touchAction = $("stage").style.touchAction = page.scrollWidth > page.clientWidth + 2 ? "auto" : "";
  },
  async turn(by) {
    const to = this.number + by;
    if (to >= 1 && to <= this.doc.numPages) await this.goTo(String(to));
  },
  first() { return this.number === 1; },
  last() { return this.number === this.doc.numPages; },
  place() { return String(this.number); },
  percent() { return (this.number / this.doc.numPages) * 100; },
  here(place) { return Number(place) === this.number; },
  tocHere(entry) { return entry === toc.filter((t) => t.page <= this.number).pop(); },
  tocGo(entry) { return this.goTo(String(entry.page)); },
  label() { return `Page ${this.number}`; },
  where() { return `Page ${this.number} of ${this.doc.numPages}`; },
};

// --- Moving around and saving the place ---

async function go(move) {
  if (busy) return;
  busy = true;
  try { await move(); update(); } catch (error) { console.error(error); $("where").textContent = "That page could not be opened. Try again."; }
  busy = false;
}

let timer, unsaved = false;
function update() {
  const percent = book.percent();
  $("bar").value = percent;
  $("where").textContent = `${book.where()} · ${Math.round(percent)}%`;
  $("prev").disabled = book.first();
  $("next").disabled = book.last();
  $("mark").setAttribute("aria-pressed", marks.some((m) => book.here(m.place)));
  document.querySelectorAll("#toc button").forEach((b, n) => b.toggleAttribute("aria-current", Boolean(book.tocHere(toc[n]))));
  unsaved = true;
  clearTimeout(timer);
  timer = setTimeout(save, 700);
}
const spot = () => ({ place: book.place(), percent: book.percent().toFixed(2) });
function save() {
  if (!unsaved) return;
  unsaved = false;
  ask(`${base}/progress`, spot()).catch(() => { unsaved = true; });
}
function saveOnLeaving() {
  if (!unsaved || !book) return;
  unsaved = false;
  navigator.sendBeacon(`${base}/progress`, new URLSearchParams({ csrf, ...spot() }));
}
addEventListener("pagehide", saveOnLeaving);
document.addEventListener("visibilitychange", () => { if (document.hidden) saveOnLeaving(); });

$("next").onclick = () => go(() => book.turn(1));
$("prev").onclick = () => go(() => book.turn(-1));
addEventListener("keydown", (event) => {
  if (!book || event.ctrlKey || event.altKey || event.metaKey) return;
  if (event.key === "Escape") return panel(null);
  if (!$("contents").hidden || !$("look").hidden) return;
  const onButton = event.target.closest("button, a");
  if (event.key === "ArrowRight" || event.key === "PageDown" || (event.key === " " && !onButton)) { event.preventDefault(); $("next").click(); }
  if (event.key === "ArrowLeft" || event.key === "PageUp") { event.preventDefault(); $("prev").click(); }
});
let touch;
$("stage").addEventListener("touchstart", (e) => { touch = e.touches.length === 1 ? e.touches[0] : null; }, { passive: true });
$("stage").addEventListener("touchend", (e) => {
  if (!touch || !book || (kind === "pdf" && page.scrollWidth > page.clientWidth + 2)) return;
  const dx = e.changedTouches[0].clientX - touch.clientX, dy = e.changedTouches[0].clientY - touch.clientY;
  if (Math.abs(dx) > 50 && Math.abs(dx) > 2 * Math.abs(dy)) $(dx < 0 ? "next" : "prev").click();
}, { passive: true });
let resizing;
addEventListener("resize", () => { clearTimeout(resizing); resizing = setTimeout(() => { if (book) go(() => book.relay()); }, 150); });

// --- Contents and bookmarks ---

function panel(name) {
  for (const id of ["contents", "look"]) {
    const open = id === name && $(id).hidden;
    $(id).hidden = !open;
    $(`open-${id}`).setAttribute("aria-expanded", open);
  }
}
$("open-contents").onclick = () => panel("contents");
$("open-look").onclick = () => panel("look");
$("stage").addEventListener("click", () => panel(null));

function button(text, click) {
  const made = document.createElement("button");
  made.textContent = text;
  made.onclick = click;
  return made;
}
function listToc() {
  $("toc").replaceChildren(...toc.map((entry) => {
    const line = document.createElement("li");
    line.className = `l${entry.level || 0}`;
    line.append(button(entry.title, () => { panel(null); go(() => book.tocGo(entry)); }));
    return line;
  }));
}
function listMarks() {
  if (!marks.length) {
    const none = document.createElement("li");
    none.className = "none";
    none.textContent = "Press Bookmark to keep a page here.";
    return $("marks").replaceChildren(none);
  }
  $("marks").replaceChildren(...marks.map((mark) => {
    const line = document.createElement("li");
    const remove = button("Remove", () => unmark(mark));
    remove.className = "remove";
    line.append(button(`${mark.label} (${Math.round(mark.percent)}%)`, () => { panel(null); go(() => book.goTo(mark.place)); }), remove);
    return line;
  }));
}
async function unmark(mark) {
  await ask(`/read/bookmarks/${mark.id}/remove`, {});
  marks = marks.filter((m) => m !== mark);
  listMarks();
  update();
}
$("mark").onclick = async () => {
  if (!book) return;
  const here = marks.find((m) => book.here(m.place));
  try {
    if (here) return await unmark(here);
    marks.push(await ask(`${base}/bookmarks`, { ...spot(), label: book.label() }));
    marks.sort((a, b) => a.percent - b.percent);
    listMarks();
    update();
  } catch { $("where").textContent = "The bookmark could not be saved. Try again."; }
};

// --- Text size and colours ---

function look(save) {
  document.body.dataset.theme = theme;
  $("size").textContent = `${Math.round((size / 19) * 100)}%`;
  $("smaller").disabled = size <= 14;
  $("bigger").disabled = size >= 34;
  document.querySelectorAll("[data-set]").forEach((b) => b.setAttribute("aria-pressed", b.dataset.set === theme));
  if (save) ask("/read/look", { size, theme }).catch(() => {});
}
const resize = (by) => () => {
  if (!book || busy) return;
  size = Math.max(14, Math.min(34, size + by));
  look(true);
  go(() => book.relay());
};
$("smaller").onclick = resize(-2);
$("bigger").onclick = resize(2);
document.querySelectorAll("[data-set]").forEach((b) => { b.onclick = () => { theme = b.dataset.set; look(true); }; });

(async () => {
  look(false);
  try {
    const data = await ask(`${base}/contents`);
    marks = data.bookmarks;
    toc = data.toc || [];
    const opening = kind === "pdf" ? pdfBook : textBook;
    await opening.open(data);
    book = opening;
    message.textContent = "";
    listToc();
    listMarks();
    update();
    $("stage").focus();
  } catch (error) {
    console.error(error);
    stop(error.name === "PasswordException" ? "This PDF needs a password, so it can't be opened here."
      : "This book could not be opened. Close it and try again.");
  }
})();
