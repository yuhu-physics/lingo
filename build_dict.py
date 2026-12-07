#!/usr/bin/env python3
"""Build Lingo's offline dictionary (~/.local/share/lingo/dict/lingo_dict.sqlite) from:
  ECDICT   (English -> Chinese, phonetics, inflections; MIT)  https://github.com/skywind3000/ECDICT
  CC-CEDICT (Chinese -> English, pinyin; CC BY-SA 4.0)        https://www.mdbg.net/chinese/dictionary?page=cedict
Download first (see README "Dictionary"), then: python3 build_dict.py
"""
import csv
import gzip
import os
import re
import sqlite3
import sys

D = os.path.expanduser("~/.local/share/lingo/dict")
SRC = os.path.join(D, "src")
OUT = os.path.join(D, "lingo_dict.sqlite")

TONES = {"a": "āáǎà", "e": "ēéěè", "i": "īíǐì", "o": "ōóǒò", "u": "ūúǔù", "ü": "ǖǘǚǜ"}


def tone_mark(syl):
    """'zhong1' -> 'zhōng', 'lu:4' -> 'lǜ', 'r5' -> 'r'."""
    m = re.fullmatch(r"([A-Za-zü:]+)([1-5])", syl)
    if not m:
        return syl
    s, t = m.group(1).replace("u:", "ü").replace("U:", "Ü"), int(m.group(2))
    if t == 5:
        return s
    low = s.lower()
    if "a" in low:
        i = low.index("a")
    elif "e" in low:
        i = low.index("e")
    elif "ou" in low:
        i = low.index("o")
    else:
        idx = [k for k, ch in enumerate(low) if ch in "aeiouü"]
        if not idx:
            return s
        i = idx[-1]
    v = low[i]
    mk = TONES[v][t - 1]
    if s[i].isupper():
        mk = mk.upper()
    return s[:i] + mk + s[i + 1:]


def main():
    tmp = OUT + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    db = sqlite3.connect(tmp)
    db.execute("CREATE TABLE en (word TEXT PRIMARY KEY COLLATE NOCASE, phonetic TEXT, definition TEXT,"
               " translation TEXT, exchange TEXT, frq INTEGER) WITHOUT ROWID")
    db.execute("CREATE TABLE zh (simp TEXT, trad TEXT, pinyin TEXT, en TEXT)")
    n = 0
    with open(os.path.join(SRC, "ecdict.csv"), newline="", encoding="utf-8") as f:
        rows = []
        for r in csv.DictReader(f):
            tr = (r.get("translation") or "").replace("\\n", "\n").strip()
            ex = (r.get("exchange") or "").strip()
            if not tr and "0:" not in ex:
                continue
            rows.append((r["word"].strip(), (r.get("phonetic") or "").strip(),
                         (r.get("definition") or "").replace("\\n", "\n").strip(), tr, ex,
                         int(r.get("frq") or 0)))
            if len(rows) >= 50000:
                db.executemany("INSERT OR IGNORE INTO en VALUES (?,?,?,?,?,?)", rows)
                n += len(rows)
                rows = []
        db.executemany("INSERT OR IGNORE INTO en VALUES (?,?,?,?,?,?)", rows)
        n += len(rows)
    print("en entries:", n)
    m = 0
    with gzip.open(os.path.join(SRC, "cedict.txt.gz"), "rt", encoding="utf-8") as f:
        rows = []
        for line in f:
            if line.startswith("#"):
                continue
            mt = re.match(r"(\S+) (\S+) \[([^\]]*)\] /(.*)/\s*$", line)
            if not mt:
                continue
            trad, simp, py, en = mt.groups()
            py = " ".join(tone_mark(s) for s in py.split())
            rows.append((simp, trad, py, "; ".join(en.split("/"))))
        db.executemany("INSERT INTO zh VALUES (?,?,?,?)", rows)
        m = len(rows)
    db.execute("CREATE INDEX zh_simp ON zh(simp)")
    db.execute("CREATE INDEX zh_trad ON zh(trad)")
    db.commit()
    db.execute("VACUUM")
    db.close()
    os.replace(tmp, OUT)
    print("zh entries:", m, "->", OUT, f"{os.path.getsize(OUT) / 1e6:.0f} MB")


if __name__ == "__main__":
    sys.exit(main())
