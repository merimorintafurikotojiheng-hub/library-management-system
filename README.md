# Library Management System

A web app that runs a library's daily work: the catalogue, members, lending, returns, fines and
reservations. It is written in Python with Flask, and keeps its data in one SQLite file.

## Install it on Windows

Download the Setup file from the latest version under **Releases** and open it. You don't need Python.
Windows may warn that it doesn't recognise the program, because it has no paid signing certificate.
Choose **More info**, then **Run anyway**.

The first page asks you to create the librarian account. Tick the sample data box there if you want
something to try it with.

## Run it from the code

You need [Python 3.10 or later](https://www.python.org/downloads/).

**Windows:** double-click `start.bat`.

**Any system:**

```
python -m venv .venv
.venv/bin/pip install -r requirements.txt      # Windows: .venv\Scripts\pip
.venv/bin/python app.py                        # Windows: .venv\Scripts\python
```

Then open http://localhost:8000.

## What it does

| Goal | How the software meets it |
| --- | --- |
| Book management | Catalogue with shelf, category and ISBN. Record orders, then press Receive to add the copies. |
| Easy to use | One window with plain screens for librarians, and a simpler view for members. |
| Automation | Due dates, fines, holds for the next person waiting, and reminders before and after the due date. |
| Inventory | Suggests books to reorder when people are waiting, copies are few, or a popular book is always out. |
| Search | Any words from the title, author, category, publisher or ISBN, with year, category and sorting. |
| Member accounts | Members ask for an account, see their history, renew, reserve and choose favourite categories. |
| Reports | Loans by month, popular books and categories, on-time returns, fines and spending. CSV downloads. |
| Security | Members, librarians and administrators see only what they should. Activity log, hashed passwords, and a wait after five wrong ones. |
| Other systems | CSV import and export, and a read-only web API with keys. |
| Growth | Works for several computers on one network. Tried with 50,000 books, 10,000 members and 200,000 loans. |

## Members and the reader

Members land on their own library, not the staff dashboard. They can browse and filter the catalogue, keep
books on three shelves (Currently Reading, Saved, Finished), reserve printed books and read digital ones.

| Plan | Price | Lasts |
| --- | --- | --- |
| Monthly | $5 | 1 month |
| 6-Month | $25 | 6 months |
| Annual | $50 | 1 year |

- Every plan opens all digital books at `/read/<book id>`. Without one, the reader shows the plans instead.
- Each payment is for a fixed time. Nothing is charged again by itself, and buying early adds to the time left.
- Access is checked on every page, so it ends on the last day. Shelves, bookmarks and places are kept.
- A librarian adds a digital copy (EPUB, PDF or text) on the book's page. Copy-protected EPUB files don't work.
- Someone with a plan could still copy what they can see. Add only books that you have the right to share.

### Taking payments

A librarian can record a payment on the member's page. An administrator chooses how online payment works
under **Settings**:

- **At the desk only.**
- **Practice payments:** a pretend checkout for testing. These plans stop working when you change the setting.
- **Stripe:** paste your secret key. A key that starts with `sk_test_` uses Stripe's test cards and takes no
  real money. When a member comes back from Stripe, the app asks Stripe whether they paid, and it checks
  again every few minutes, so this works without a public address.

If the library has a public HTTPS address, you can also add a Stripe webhook for `/webhooks/stripe` with the
events `checkout.session.completed` and `checkout.session.async_payment_succeeded`, and paste its signing secret.
Refunds are made in Stripe. Then cancel the payment on the member's page to take the time back.

### Sample accounts

Ticking the sample box at setup, or **Settings, Samples for testing**, adds three digital books and:

| Email | Plan |
| --- | --- |
| `active@example.com` | Active 6-Month plan |
| `expired@example.com` | Expired Monthly plan |
| `noplan@example.com` | None |

The password for all three is `sample-reader`. Deactivate them before you use the library for real.

## Lending rules

- A loan lasts 14 days, and a member can have 5 books at once.
- A loan can be renewed twice, unless it is overdue or someone is waiting for the book.
- A late return costs 0.25 per day. The amount is fixed when the book comes back.
- A member with an overdue book or an unpaid fine can't borrow until it is settled.
- When a reserved book comes back, it is held for 3 days for the person who has waited longest.

Librarians can change these numbers under **Settings**.

## Your data

The installed program keeps everything in `%LOCALAPPDATA%\Library Management System\data`, and removing
the program leaves that folder in place. When you run from the code, it is the `data` folder here, which
git ignores. To back up, close the app and copy that folder.

**Settings** also has a button that downloads a backup while the app is open. To go back to it, close the
app, unzip it and put `library.db` and the `books` folder in that folder. The backup holds personal details, and
the email password and Stripe key if you saved them, so keep it safe.

Only your own computer can open the app at first. An administrator can share it with other computers on
the network under **Settings**. From the code, set the environment variable `LIBRARY_HOST=0.0.0.0`. The app uses plain HTTP, so put it
behind an HTTPS proxy before you use it on a network you don't trust or on the internet.

## Connecting another system

Make a key under **Settings**, and send it with each request as `Authorization: Bearer <key>`. The app has
to be open. The address is `http://localhost:8000` on the same computer.

| Address | Returns |
| --- | --- |
| `/api/books` | Books. Accepts `q`, `author`, `category`, `digital=1`, `from`, `to` and `free=1` |
| `/api/books/<id>` | One book |
| `/api/members` | Members (needs a key that may read people) |
| `/api/loans` | Loans, or only open ones with `open=1` (needs a key that may read people) |

Lists have 25 items a page. Add `page=2` and so on while `more` is `true`.

## Code

- `library.py`: the database and the lending rules
- `app.py`: the staff pages and the API
- `member_pages.py`: the member pages and the reader's routes
- `web.py`: sign-in state, permissions and forms, shared by both
- `membership.py`: plans, shelves and reading progress
- `payments.py`: Stripe
- `digital.py`: opens EPUB and text files and cleans them for the reader
- `jobs.py`: notices and email, sent in the background
- `templates/` and `static/`: the screens and their styling
- `tests/`: run them with `python -m unittest discover tests`
- `desktop.py`: the Windows program, which shows the app in its own window
- `packaging/`: builds the installer with `python packaging/build.py` on Windows

To publish a new version, change `VERSION` and push to `main`. GitHub builds the installer, tests it
and adds it to Releases.

Published by KhomLyheng.

PDF pages are drawn with [pdf.js](https://mozilla.github.io/pdf.js/), under the Apache 2.0 licence in
`static/pdfjs/LICENSE`.
