#!/usr/bin/env python3
"""askzim.py - ask a local LLM questions, answered from your offline Kiwix library.

Needs two programs already running (Python 3.9+, nothing to install):
  1. kiwix-serve   (start.sh / start.bat on the drive)          http://localhost:8080
  2. llama-server  from llama.cpp, with a model from models/:
        llama-server -m models/<file>.gguf --port 8081 -c 16384    http://localhost:8081

  python3 askzim.py "How do I purify water with bleach?"
  python3 askzim.py                         interactive; blank line quits
  python3 askzim.py -b wikipedia_en_medicine_maxi "treating a burn"
  python3 askzim.py --list-books            show the book names you can use with -b

How it works: the model first turns your question into search keywords, kiwix-serve finds
matching articles, their text is handed to the model, and the model answers from that text
only. It always prints the articles it used, so you can read the real source. Small models
can still misread an article: for medicine or safety, trust the article, not the summary.
"""
import argparse, json, re, sys, urllib.request, urllib.error
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from urllib.parse import quote, unquote, urlencode, urlparse

UA = {"User-Agent": "askzim/1.0"}

def get(url, timeout=60):
    with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
        return r.read()

def post_json(url, payload, timeout=600):
    req = urllib.request.Request(url, json.dumps(payload).encode(), {**UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())

def local(tag):
    return tag.rsplit("}", 1)[-1].lower()

def list_books(kiwix):
    """Book names from kiwix-serve's OPDS catalog (the names that /search accepts as books.name)."""
    xml = get(f"{kiwix}/catalog/v2/entries?count=-1").decode("utf-8", "replace")
    return sorted(set(re.findall(r"<name>([^<]+)</name>", xml)))

def search(kiwix, query, books, n):
    q = [("pattern", query), ("pageLength", n), ("format", "xml")] + [("books.name", b) for b in books]
    root = ET.fromstring(get(f"{kiwix}/search?{urlencode(q)}"))
    out = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        f = {}
        for c in el:
            k = local(c.tag)
            if k == "link":
                f["link"] = (c.text or "").strip() or c.attrib.get("href", "")
            elif k in ("title", "description", "summary"):
                f[k if k == "title" else "snippet"] = re.sub(r"<[^>]+>", "", c.text or "").strip()
        if f.get("link"):
            out.append(f)
    return out

def raw_url(kiwix, link):
    """Turn a search-result link into the /raw/ URL of the article."""
    path = unquote(urlparse(link).path + ("#" + urlparse(link).fragment if urlparse(link).fragment else ""))
    m = re.search(r"/(?:content/|viewer#)([^/]+)/(.+)$", path)
    if not m:
        return None
    return f"{kiwix}/raw/{quote(m.group(1))}/content/{quote(m.group(2), safe='/')}"

class Text(HTMLParser):
    SKIP = {"script", "style", "nav", "header", "footer", "noscript", "table"}
    def __init__(self):
        super().__init__(); self.out, self.skip = [], 0
    def handle_starttag(self, t, a):
        if t in self.SKIP: self.skip += 1
        if t in ("p", "br", "li", "h1", "h2", "h3", "h4", "tr"): self.out.append("\n")
    def handle_endtag(self, t):
        if t in self.SKIP and self.skip: self.skip -= 1
    def handle_data(self, d):
        if not self.skip: self.out.append(d)

def article_text(kiwix, link, limit):
    url = raw_url(kiwix, link)
    if not url:
        return ""
    p = Text(); p.feed(get(url).decode("utf-8", "replace"))
    t = re.sub(r"\n\s*\n+", "\n", re.sub(r"[ \t]+", " ", "".join(p.out))).strip()
    return t[:limit]

def chat(llm, messages, **kw):
    r = post_json(f"{llm}/v1/chat/completions", {"messages": messages, "temperature": 0.2, **kw})
    return r["choices"][0]["message"]["content"].strip()

def keywords(llm, question):
    try:
        k = chat(llm, [{"role": "user", "content":
            "Write 3 to 6 search keywords (no sentences, no punctuation, separated by spaces) for finding "
            f"an encyclopedia article that answers this question:\n{question}"}], max_tokens=40)
        k = re.sub(r"[^\w\s-]", " ", k.splitlines()[0] if k else "").strip()
        return k or question
    except Exception:
        return question

def ask(a, question):
    kw = question if a.no_rewrite else keywords(a.llm, question)
    print(f"[searching: {kw}]")
    hits = search(a.kiwix, kw, a.book, a.top * 2)[: a.top]
    if not hits and kw != question:
        hits = search(a.kiwix, question, a.book, a.top * 2)[: a.top]
    docs = []
    for h in hits:
        try:
            t = article_text(a.kiwix, h["link"], a.chars)
        except Exception as e:
            print(f"[could not read {h.get('title','?')}: {e}]"); continue
        if t: docs.append((h, t))
    if not docs:
        print("No matching articles found. Try different words, or pick books with -b."); return
    ctx = "\n\n".join(f"[{i}] {h.get('title','?')}\n{t}" for i, (h, t) in enumerate(docs, 1))
    system = ("Answer the question using ONLY the numbered excerpts below. Cite them like [1]. "
              "If the excerpts do not contain the answer, say so plainly; do not guess. "
              "For medical or safety matters, give the excerpt's wording and advise reading the full article.")
    ans = chat(a.llm, [{"role": "system", "content": system},
                       {"role": "user", "content": f"Excerpts:\n{ctx}\n\nQuestion: {question}"}])
    print("\n" + ans + "\n\nArticles used:")
    for i, (h, _) in enumerate(docs, 1):
        print(f"  [{i}] {h.get('title','?')}  {a.kiwix}{h['link'] if h['link'].startswith('/') else '/' + h['link']}")

def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("question", nargs="*")
    ap.add_argument("--kiwix", default="http://localhost:8080")
    ap.add_argument("--llm", default="http://localhost:8081")
    ap.add_argument("-b", "--book", action="append", default=[], help="limit to this book name (repeatable)")
    ap.add_argument("--top", type=int, default=3, help="articles to read (default 3)")
    ap.add_argument("--chars", type=int, default=4000, help="max characters taken from each article")
    ap.add_argument("--no-rewrite", action="store_true", help="search with your exact words")
    ap.add_argument("--list-books", action="store_true")
    a = ap.parse_args()
    try:
        if not a.book:
            a.book = list_books(a.kiwix)
        if a.list_books:
            print("\n".join(a.book) or "(no books found)"); return 0
        if not a.book:
            print("kiwix-serve returned no book names; pass one with -b (see --list-books)."); return 1
        if a.question:
            ask(a, " ".join(a.question)); return 0
        while True:
            q = input("\nQuestion> ").strip()
            if not q: return 0
            ask(a, q)
    except urllib.error.URLError as e:
        print(f"Cannot reach a server ({e.reason}). Is kiwix-serve on {a.kiwix} and llama-server on {a.llm}?"); return 1
    except (EOFError, KeyboardInterrupt):
        return 0

if __name__ == "__main__":
    sys.exit(main())
