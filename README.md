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

| Librarians | Members |
| --- | --- |
| Add, edit, search and remove books | Search the catalogue |
| Register, edit and deactivate members | See their loans, due dates and fines |
| Issue, return and renew loans | Renew a loan |
| Record fine payments | Reserve a book when every copy is out |
| Manage reservations | Cancel a reservation |
| See reports and download CSV files | |
| Change the lending rules and add librarians | |

A member can sign in once a librarian gives them a password on the member's edit page.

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

Only your own computer can open the app. To let others on your network use it, run it from the code with
the environment variable `LIBRARY_HOST=0.0.0.0`. The app uses plain HTTP, so put it
behind an HTTPS proxy before you use it on a network you don't trust or on the internet.

## Code

- `library.py`: the database and the lending rules
- `app.py`: the web pages
- `templates/` and `static/`: the screens and their styling
- `tests/`: run them with `python -m unittest discover tests`
- `desktop.py`: the Windows program, which shows the app in its own window
- `packaging/`: builds the installer with `python packaging/build.py` on Windows

To publish a new version, change `VERSION` and push to `main`. GitHub builds the installer, tests it
and adds it to Releases.

Published by KhomLyheng.
