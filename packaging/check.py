"""Try the installed program from outside: set it up, then open the sample books in the reader."""
import http.cookiejar
import json
import re
import sys
import urllib.parse
import urllib.request

base = sys.argv[1]


def visitor():
    return urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))


def send(person, path, **form):
    page = person.open(base + path).read().decode()
    form["csrf"] = re.search(r'name="csrf" value="([^"]+)"', page)[1]
    return person.open(base + path, urllib.parse.urlencode(form).encode()).read().decode()


librarian = visitor()
page = send(librarian, "/setup", library_name="Check", name="Lee", email="lee@example.com",
            password="long-enough", samples="1")
assert "Your library is ready" in page

member = visitor()
assert "Welcome, Nora" in send(member, "/login", email="active@example.com",
                               password="sample-reader")
shelf = member.open(base + "/books?show=digital").read().decode()
books = sorted(set(re.findall(r"/books/(\d+)", shelf)))
assert len(books) == 3, books
kinds = []
for book in books:
    reader = member.open(f"{base}/read/{book}").read().decode()
    kinds.append(re.search(r'data-kind="(\w+)"', reader)[1])
    if kinds[-1] == "pdf":
        assert member.open(f"{base}/read/{book}/file").read(5) == b"%PDF-"
    else:
        assert json.load(member.open(f"{base}/read/{book}/chapter/0"))["html"]
assert sorted(kinds) == ["epub", "pdf", "text"], kinds
for path in ("reader.js", "pdfjs/pdf.min.mjs", "pdfjs/pdf.worker.min.mjs"):
    kind = member.open(f"{base}/static/{path}").headers.get_content_type()
    assert kind == "text/javascript", (path, kind)

stranger = visitor()
send(stranger, "/login", email="expired@example.com", password="sample-reader")
try:
    stranger.open(f"{base}/read/{books[0]}")
    raise SystemExit("An expired member could read a book")
except urllib.error.HTTPError as error:
    assert error.code == 402 and b"Renew to keep reading" in error.read()
print("Reader check passed")
