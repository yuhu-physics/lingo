#!/usr/bin/env python3
"""Lingo - local English check / Chinese<->English popup (GTK4 + libadwaita).

Select text anywhere, press the hotkey (default Super+T). Two panes, left | right:
  left  = your text, always editable. For English, problems are underlined in red; hover (or
          click) one for a small card with the fix: click the fix to accept it, or Dismiss.
  right = 中文 meaning of what you wrote (English input) or the English translation (Chinese
          input), keeping your line breaks / lists / headings. Hover a sentence to link both sides.
While you type, only the sentences you changed are re-translated / re-checked (cached per
sentence); a mostly rewritten paragraph is re-translated as a whole.
Copy buttons put the result into BOTH the PRIMARY selection (middle-click) and
the clipboard (Ctrl+V).

Inference: a local llama-server (llama.cpp, CUDA) started on demand by this app.
  * model unloads from GPU after `sleep_seconds` idle (server's own sleep mode)
  * server process + this app exit after `exit_minutes` idle (zero GPU/RAM left)
Config: ~/.config/lingo/config.json (Preferences dialog writes it; see DEFAULTS).
"""
import ctypes
import difflib
import glob
import http.client
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

APP_ID = os.environ.get("LINGO_APP_ID", "io.github.yuhu_physics.Lingo")  # override only for tests
VERSION = "1.0.0"
HOME = os.path.expanduser("~")
CONFIG_PATH = os.environ.get("LINGO_CONFIG", os.path.join(HOME, ".config", "lingo", "config.json"))
RUNTIME_DIR = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "lingo")
DATA_DIR = os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(HOME, ".local/share")), "lingo")
MODELS_DIR = os.path.join(DATA_DIR, "models")
DICT_PATH = os.path.join(DATA_DIR, "dict", "lingo_dict.sqlite")


def find_server():
    """Newest ~/.local/opt/llama.cpp-*/bin/llama-server (install.sh builds there), else one on PATH."""
    cands = sorted(glob.glob(os.path.join(HOME, ".local/opt/llama.cpp-*/bin/llama-server")), key=os.path.getmtime)
    return cands[-1] if cands else (shutil.which("llama-server") or "llama-server")


def find_model():
    """Preferred GGUF in the models dir (Q5 before Q4, larger before smaller)."""
    ms = glob.glob(os.path.join(MODELS_DIR, "*.gguf"))
    rank = lambda p: (("Q5" in p) * 2 + ("Q4" in p), os.path.getsize(p))  # noqa: E731
    return max(ms, key=rank) if ms else os.path.join(MODELS_DIR, "Qwen3.5-4B-Q4_K_M.gguf")


DEFAULTS = {
    "server_bin": "",       # empty = auto (find_server)
    "model": "",            # empty = auto (find_model)
    "port": 8766,
    "ctx": 8192,            # total context, shared by the 2 parallel slots
    "gpu_layers": 99,       # 0 = CPU only
    "sleep_seconds": 300,   # unload model weights from VRAM after this idle time
    "exit_minutes": 30,     # stop server + quit app after this idle time (window hidden)
    # behaviour
    "writer": "a scientist who is a non-native English speaker",  # who writes: shapes the editing prompt
    "field": "science",     # terminology domain for translations, e.g. "nuclear physics"
    "style": "Academic",
    "mode": "auto",         # header dropdown: auto | en | zh | en2zh (remembered)
    "correct": True,        # English: grammar correction shown in the input pane
    "correct_level": "essential",  # essential (real errors only) | standard | native
    "live": True,           # update while typing (only changed sentences are re-sent)
    "live_delay_ms": 700,   # pause before a live update
    "grammar_idle_ms": 1800,  # the sentence being typed is checked only after this pause
    "meaning": True,        # English: Chinese meaning in the right pane
    "dict_context": True,   # dictionary panel: also ask the model for the meaning in this sentence
    "alternatives": "ask",  # rewrites (3 alternative versions): ask (Rewrite button) | always
    "glossary": "",         # comma-separated terms never to change / translate
    "auto_run": True,       # run as soon as the window opens with a selection
    "hide_after_copy": True,
    "max_chars": 12000,
    "chunk_chars": 900,     # long text is processed in paragraphs/pieces of at most this size
    # appearance
    "color_scheme": "system",  # system | light | dark
    "accent": "system",       # system | lime | indigo | amber | rose
    "tone": "default",        # default | ink | slate | forest | navy | plum | warm
    "font_size_pt": 11.5,
    "layout": "side",         # side (left | right, always) | auto (stacked when narrow) | stacked
    "win_w": 1100,
    "win_h": 620,
    "pane_frac": 0.56,
    # In-app keyboard shortcuts: all empty by default (the only key Lingo sets is the GNOME hotkey,
    # Super+T, made by install.sh). Map an action to a GTK accelerator to enable it, e.g.
    # {"run": "<Control>Return", "copy_main": "<Control>1", "hide": "Escape"}. Actions: see SHORTCUT_ACTIONS.
    "shortcuts": {},
}
OBSOLETE_KEYS = ("model_label", "auto_explain")

STYLES = ["Academic", "Email", "Casual"]
STYLE_HINT = {
    "Academic": "a scientific paper, technical note or talk slide (precise, concise, formal)",
    "Email": "a professional but friendly work email",
    "Casual": "a casual conversation or chat message",
}
MODES = [("auto", "Auto"), ("en", "Polish English"), ("zh", "中文 → English"), ("en2zh", "English → 中文")]


SHORTCUT_ACTIONS = {
    "run": "run again",
    "grab": "use the current mouse selection",
    "copy_main": "copy main result (left / corrected text)",
    "copy_second": "copy second result (right / translation)",
    "commit": "accept edits and keep editing",
    "zoom_in": "larger text",
    "zoom_out": "smaller text",
    "zoom_reset": "default text size",
    "prefs": "preferences",
    "hide": "close dictionary / hide window",
}
_SHORTCUT_MODS = None


def parse_shortcuts(mapping):
    """{"action": "<Control>Return"} -> {(keyval, mods): action}; bad or unknown entries are reported and skipped."""
    global _SHORTCUT_MODS
    if _SHORTCUT_MODS is None:
        M = Gdk.ModifierType
        _SHORTCUT_MODS = M.CONTROL_MASK | M.SHIFT_MASK | M.ALT_MASK | M.SUPER_MASK
    out = {}
    for action, accel in (mapping or {}).items():
        if not accel:
            continue
        if action not in SHORTCUT_ACTIONS:
            print(f"lingo: unknown shortcut action {action!r}", file=sys.stderr)
            continue
        ok, keyval, mods = Gtk.accelerator_parse(accel)
        if not ok or not keyval:
            print(f"lingo: cannot parse shortcut {accel!r} for {action}", file=sys.stderr)
            continue
        out[(Gdk.keyval_to_lower(keyval), int(mods & _SHORTCUT_MODS))] = action
    return out


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH) as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    except Exception as e:  # bad json: keep defaults, report on stderr
        print(f"lingo: config error {e}", file=sys.stderr)
    for k in OBSOLETE_KEYS:
        cfg.pop(k, None)
    if not cfg["server_bin"] or not os.path.exists(cfg["server_bin"]):
        cfg["server_bin"] = find_server()
    if not cfg["model"] or not os.path.exists(cfg["model"]):
        cfg["model"] = find_model()
    cfg["model_label"] = model_label(cfg["model"])
    return cfg


def save_config(cfg):
    """Write only settings that differ from DEFAULTS, so later default changes still reach the user."""
    try:
        os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
        tmp = CONFIG_PATH + ".tmp"
        with open(tmp, "w") as f:
            auto = {"server_bin": find_server(), "model": find_model()}
            out = {k: v for k, v in cfg.items()
                   if k != "model_label" and DEFAULTS.get(k) != v and auto.get(k) != v}
            json.dump(out, f, indent=2, ensure_ascii=False)
        os.replace(tmp, CONFIG_PATH)
    except Exception as e:  # noqa: BLE001
        print(f"lingo: cannot save config: {e}", file=sys.stderr)


def model_label(path):
    name = os.path.basename(path).removesuffix(".gguf")
    m = re.match(r"(.+?)-(Q\d)", name)
    return f"{m.group(1)} {m.group(2)}" if m else name


# --------------------------------------------------------------------------- text
CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")
LATIN_WORD_RE = re.compile(r"[A-Za-z]+")


def detect_mode(text):
    """'zh' = mainly Chinese, 'en' = English (may contain some Chinese words)."""
    cjk = len(CJK_RE.findall(text))
    words = len(LATIN_WORD_RE.findall(text))
    if cjk == 0:
        return "en"
    return "zh" if cjk >= words else "en"  # one Chinese character ~ one word


def est_tokens(text):
    return len(CJK_RE.findall(text)) + len(text) // 4 + 8


def _glossary_rule(cfg, translate=False):
    terms = [t.strip() for t in (cfg.get("glossary") or "").split(",") if t.strip()]
    if not terms:
        return ""
    if translate:
        return " Keep these terms exactly as written, untranslated: " + ", ".join(terms) + "."
    return " Never change these terms: " + ", ".join(terms) + "."


CORRECT_LEVELS = [("essential", "Essential"), ("standard", "Standard"), ("native", "Native")]
_LEVEL_RULES = {
    "essential": (
        "Fix ONLY clear errors: grammar (subject-verb agreement, tense, articles, singular/plural, "
        "word form), spelling, wrong prepositions and broken punctuation. Do NOT change word choice, "
        "style, tone, word order or sentence structure when the original is grammatically correct and "
        "understandable, even if a native speaker would phrase it differently. Do not add or remove "
        "commas unless one is required. Prefer leaving a sentence unchanged over improving it."
    ),
    "standard": (
        "Correct grammar, spelling, articles, prepositions, word choice and awkward phrasing. "
        "Make minimal edits: fix real errors, do not swap correct words for synonyms, and only "
        "rephrase a sentence if it is unclear or unnatural."
    ),
    "native": (
        "Correct all errors and make the text read as if written by a fluent native speaker: fix "
        "unidiomatic word choice, collocations and awkward or non-native sentence structure, and "
        "rephrase where it clearly improves clarity or flow. Do not add new content."
    ),
}


def fix_prompt(style, cfg):
    hint = STYLE_HINT.get(style, STYLE_HINT["Academic"])
    rule = _LEVEL_RULES.get(cfg.get("correct_level"), _LEVEL_RULES["essential"])
    return (
        f"You are a careful English editor for {cfg.get('writer') or DEFAULTS['writer']}. "
        f"The text is for {hint}. {rule} Keep the meaning, technical terms, symbols, numbers, LaTeX "
        "and line breaks. If the text contains Chinese words or phrases, replace each with the most "
        "suitable English. If the text is already correct, return it unchanged."
        + _glossary_rule(cfg)
        + " Output ONLY the corrected text, no quotes, no comments."
    )


def meaning_prompt(cfg):
    return (
        "Translate the user's text into natural Simplified Chinese so the reader can check what it "
        "really means. Translate faithfully, including any grammatical mistakes' effect on meaning; "
        "do not improve it. Keep standard abbreviations, symbols and units as they are."
        + _glossary_rule(cfg, translate=True)
        + " Output ONLY the translation."
    )


def to_en_prompt(style, cfg):
    hint = STYLE_HINT.get(style, STYLE_HINT["Academic"])
    return (
        f"Translate the user's Chinese text into natural, idiomatic English suitable for {hint}. "
        f"Use correct {cfg.get('field') or 'technical'} terminology. Keep numbers, symbols, LaTeX and "
        "line breaks unchanged."
        + _glossary_rule(cfg, translate=True)
        + " Output ONLY the English translation."
    )


FONT_MIN, FONT_MAX = 8.0, 28.0


def alts_prompt(style, mode="zh"):
    hint = STYLE_HINT.get(style, STYLE_HINT["Academic"])
    if mode == "zh":
        lead = f"The user wants to say the following Chinese in English, for {hint}. Give exactly 3 different "
    else:
        lead = (f"Rewrite the user's English text for {hint}, keeping the meaning, technical terms, numbers and "
                "symbols. Give exactly 3 different ")
    return (
        lead + "good English versions (e.g. more formal, more concise, more natural). Keep the paragraph "
        "structure. Plain text only: do not add LaTeX, $...$ or markdown that the original does not have. "
        "After each version add one line starting with '> ' with a short note IN CHINESE (中文) explaining "
        "its tone or when to use it.\n"
        "Output format (nothing else):\n"
        "### 1\n<English version>\n> <中文说明>\n"
        "### 2\n<English version>\n> <中文说明>\n"
        "### 3\n<English version>\n> <中文说明>"
    )


def parse_versions(text):
    """'### n / version / > note' blocks -> [(english, note)]; falls back to '1. English — 说明' lines."""
    blocks = re.split(r"(?m)^\s*#{2,}\s*\d+\s*[.:)]?\s*$", text)
    items = []
    for b in blocks[1:]:
        lines = b.strip().splitlines()
        notes = [ln.lstrip("> ").strip() for ln in lines if ln.lstrip().startswith(">")]
        body = "\n".join(ln for ln in lines if not ln.lstrip().startswith(">")).strip().strip('"“”')
        if body:
            items.append((body, " ".join(notes)))
    return items if len(items) >= 2 else parse_options(text)



def parse_options(text):
    """'1. English — 中文说明' lines -> [(english, note)]."""
    items = []
    for line in text.splitlines():
        m = re.match(r"^\s*\d+[.)、]\s*(.+?)\s*$", line)
        if not m:
            continue
        body = m.group(1)
        parts = re.split(r"\s+[—–]+\s+|\s+-{1,2}\s+(?=[^A-Za-z]*[\u4e00-\u9fff])", body, maxsplit=1)
        en = parts[0].strip().strip('"“”')
        note = parts[1].strip() if len(parts) > 1 else ""
        if en:
            items.append((en, note))
    return items


def clean_model_text(out, orig):
    """Strip typical small-model wrappers (fences, 'Corrected text:' lead-ins, added quotes)."""
    s = out.strip()
    s = re.sub(r"^```[a-zA-Z]*\n?|\n?```$", "", s).strip()
    s = re.sub(r"^(here is|here's)?\s*(the\s+)?(corrected|revised|translated)\s+(text|version)\s*:\s*\n?", "", s,
               flags=re.I).strip()
    for q1, q2 in (('"', '"'), ("“", "”")):
        if s.startswith(q1) and s.endswith(q2) and not orig.strip().startswith(q1):
            s = s[1:-1].strip()
    return s


# ---- sentences: used for chunking long paragraphs and for left/right sentence highlighting ----
ABBREV = {"e.g", "i.e", "fig", "figs", "eq", "eqs", "ref", "refs", "sec", "al", "vs", "approx", "resp", "cf",
          "no", "tab", "dr", "prof", "mr", "ms", "etc", "ca", "vol", "pp", "ch", "app"}
SENT_END = re.compile(r"[。！？]+[”’」』)）]*|[.!?]+[\"'”’)\]]*(?=\s|$)")


def split_sentences(text):
    """-> [(start, end)] covering text; each piece = one sentence incl. its trailing whitespace.
    Splits after 。！？ and after . ! ? followed by whitespace (not after e.g. / Fig. / 2.5 / et al.)."""
    spans, start = [], 0
    for m in SENT_END.finditer(text):
        end = m.end()
        if m.group(0)[0] == ".":
            w = re.search(r"([A-Za-z.]+)\.$", text[start:m.start() + 1])
            word = (w.group(1) if w else "").lower().rstrip(".")
            nxt = re.match(r"\s*(\S)", text[end:])
            if word in ABBREV or (len(word) == 1 and word.isalpha()) or (nxt and nxt.group(1).islower()):
                continue
        ws = re.match(r"\s*", text[end:]).end()
        spans.append((start, end + ws))
        start = end + ws
    if start < len(text):
        if text[start:].strip() or not spans:
            spans.append((start, len(text)))
        else:
            spans[-1] = (spans[-1][0], len(text))
    return spans


def _split_long(para, limit):
    if len(para) <= limit:
        return [[para, ""]]
    sents = [para[s:e] for s, e in split_sentences(para)]
    pieces, cur = [], ""
    for s in sents:
        while len(s) > limit:  # a single monster sentence: hard split at a space
            cut = s.rfind(" ", 0, limit)
            cut = cut if cut > limit // 2 else limit
            if cur:
                pieces.append(cur)
                cur = ""
            pieces.append(s[:cut])
            s = s[cut:]
        if cur and len(cur) + len(s) > limit:
            pieces.append(cur)
            cur = ""
        cur += s
    if cur:
        pieces.append(cur)
    out = []
    for p in pieces:
        body = p.rstrip()
        out.append([body, p[len(body):]])
    return out


def split_chunks(text, limit):
    """text -> [{'text', 'sep'}] where ''.join(text+sep) == text. Never splits inside a sentence."""
    parts = re.split(r"(\n[ \t]*\n\s*)", text)
    chunks = []
    for k in range(0, len(parts), 2):
        para = parts[k]
        sep = parts[k + 1] if k + 1 < len(parts) else ""
        body = para.rstrip()
        tail = para[len(body):]
        lead_len = len(body) - len(body.lstrip())
        if not body.strip():
            if chunks:
                chunks[-1]["sep"] += para + sep
            else:
                chunks.append({"text": "", "sep": para + sep, "lead": ""})
            continue
        lead, body = body[:lead_len], body[lead_len:]
        if chunks:
            chunks[-1]["sep"] += lead
        else:
            chunks.append({"text": "", "sep": lead})
        for b, s in _split_long(body, limit):
            chunks.append({"text": b, "sep": s})
        chunks[-1]["sep"] += tail + sep
    return [dict(c, segs=None, err=None) for c in chunks]


DIFF_TOK = re.compile(r"\s+|[A-Za-z0-9'’\-]+|[^\sA-Za-z0-9]")


def diff_segs(a, b):
    """-> [('eq', s)] / [('h', old, new)] on word tokens."""
    ta, tb = DIFF_TOK.findall(a), DIFF_TOK.findall(b)
    segs = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, ta, tb, autojunk=False).get_opcodes():
        if op == "equal":
            segs.append(("eq", "".join(ta[i1:i2])))
        else:
            segs.append(("h", "".join(ta[i1:i2]), "".join(tb[j1:j2])))
    return segs


class Doc:
    """Input text split into chunks, with per-chunk corrections as toggleable hunks. Pure Python."""

    def __init__(self, text, limit):
        self.chunks = split_chunks(text, limit)
        self.hunks = []  # {'a','b','on','why','ws','chunk'}

    def work(self):
        return [i for i, c in enumerate(self.chunks) if c["text"].strip()]

    def set_fixed(self, i, fixed):
        c = self.chunks[i]
        segs = []
        for s in diff_segs(c["text"], fixed):
            if s[0] == "eq":
                segs.append(s)
            else:
                ws = not (s[1].strip() or s[2].strip()) or s[1].split() == s[2].split()
                # the model often joins / splits lines: keep the original line structure by default
                keep_lines = ws and s[1].count("\n") != s[2].count("\n")
                self.hunks.append({"a": s[1], "b": s[2], "on": not keep_lines, "why": "", "ws": ws, "chunk": i})
                segs.append(("h", len(self.hunks) - 1))
        c["segs"] = segs

    def real_hunks(self):
        return [h for h in self.hunks if not h["ws"]]

    def pieces(self, busy=-1):
        """-> [(text, tags, hunk_id|None, counts_in_result, counts_in_original)] for rendering."""
        out = []
        for i, c in enumerate(self.chunks):
            if c["segs"] is None:
                out.append((c["text"], ["busy"] if i == busy else [], None, True, True))
            else:
                for s in c["segs"]:
                    if s[0] == "eq":
                        out.append((s[1], [], None, True, True))
                        continue
                    hid = s[1]
                    h = self.hunks[hid]
                    if h["ws"]:
                        t = h["b"] if h["on"] else h["a"]
                        out.append((t, [], None, True, len(t) == len(h["a"])))
                    elif h["on"]:
                        if h["a"].strip():
                            out.append((h["a"], ["del"], hid, False, True))
                            if h["b"].strip():
                                out.append((" ", ["gap"], hid, False, False))
                        elif h["a"]:
                            out.append((h["a"], [], None, False, True))
                        if h["b"]:
                            out.append((h["b"], ["ins"], hid, True, False))
                    else:
                        if h["a"]:
                            out.append((h["a"], ["rej"], hid, True, True))
                        else:  # rejected pure insertion: keep a tiny clickable marker
                            out.append(("‸", ["rejmark"], hid, False, False))
            if c["sep"]:
                out.append((c["sep"], [], None, True, True))
        return out

    def resolved(self):
        return "".join(p[0] for p in self.pieces() if p[3])


def align_units(text, limit):
    """Sentence units for left/right highlighting: {(chunk, sent): (start, end)} in original offsets
    (trailing whitespace excluded); (chunk, -1) = whole chunk (fallback when the model merges sentences)."""
    units, off = {}, 0
    for ci, c in enumerate(split_chunks(text, limit)):
        t = c["text"]
        if t.strip():
            units[(ci, -1)] = (off, off + len(t))
            for si, (_k, s, e) in enumerate(x for x in segment_chunk(t) if x[0] == "sent"):
                units[(ci, si)] = (off + s, off + e)
        off += len(t) + len(c["sep"])
    return units


# list / heading markers kept verbatim (must be followed by a space, so "2.5 fm" is not a marker)
MARKER_RE = re.compile(r"[ \t]*(?:(?:[-*•·▪◦‣>]|\d{1,3}[.)]|[a-zA-Z][.)]|\(\w{1,3}\)|#{1,6}|\[\d{1,3}\])[ \t]+)?")


def segment_chunk(text):
    """Structure-preserving segmentation of one chunk -> [(kind, start, end)] covering text exactly.
    kind: 'nl' (line break), 'mark' (indent / bullet / number / heading marker), 'gap' (spaces between
    sentences or trailing), 'sent' (a sentence to translate)."""
    out, pos = [], 0
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        m = MARKER_RE.match(body)
        mk = m.end() if m else 0
        if mk:
            out.append(("mark", pos, pos + mk))
        rest = body[mk:]
        base = pos + mk
        for s, e in split_sentences(rest):
            seg = rest[s:e]
            core = seg.rstrip()
            lead = len(core) - len(core.lstrip())
            if lead:
                out.append(("gap", base + s, base + s + lead))
            if core.strip():
                out.append(("sent", base + s + lead, base + s + len(core)))
            if len(seg) > len(core):
                out.append(("gap", base + s + len(core), base + e))
        if len(line) > len(body):
            out.append(("nl", pos + len(body), pos + len(line)))
        pos += len(line)
    return out


def numbered_prompt(base, n):
    return (base + f" The input is {n} numbered sentences, one per line. Translate each one separately and "
            f"output exactly {n} lines in the same order, each as '<number>. <translation>'. Nothing else.")


def numbered_fix_prompt(base, n):
    return (base + f" The input is {n} numbered sentences, one per line. Correct each one separately and "
            f"output exactly {n} lines in the same order, each as '<number>. <corrected sentence>'. Nothing else.")


def context_rule(paragraph):
    return (" For context only (do not translate it again), the full paragraph is: «" + paragraph + "».")


def sug_hunks(a, b):
    """Grammarly-style suggestions from sentence a to corrected b -> [(start, end, old, new)] on a.
    Neighbouring edits separated by one space merge; pure insertions attach to the next (or previous)
    word so there is always something to underline; whitespace-only changes are dropped."""
    raw, pos = [], 0
    for sg in diff_segs(a, b):
        if sg[0] == "eq":
            pos += len(sg[1])
            continue
        raw.append([pos, pos + len(sg[1]), sg[2]])
        pos += len(sg[1])
    merged = []
    for h in raw:
        if merged and h[0] - merged[-1][1] <= 1 and not a[merged[-1][1]:h[0]].strip():
            merged[-1][2] += a[merged[-1][1]:h[0]] + h[2]
            merged[-1][1] = h[1]
        else:
            merged.append(h)
    out = []
    for s, e, new in merged:
        old = a[s:e]
        if old.split() == new.split():
            continue
        if not old.strip():  # insertion: underline the following word (or the previous one at the end)
            m = re.match(r"\S+", a[e:])
            if m:
                new, e = new + a[e:e + m.end()], e + m.end()
            else:
                m = re.search(r"\S+\s*$", a[:s])
                if not m:
                    continue
                new, s = a[m.start():s] + new, m.start()
        out.append((s, e, a[s:e], new))
    return out


def build_segs(text, segs_src, parts, joiner, ci):
    """Rebuild one chunk's translation with the source layout: [(text, align_key|None, tag|None)].
    parts[i] = translation of the i-th sentence, or None while pending."""
    segs, si, prev = [], 0, None
    for idx, (kd, s, e) in enumerate(segs_src):
        if kd == "sent":
            if prev == "sent" and joiner:  # e.g. 。 directly followed by a sentence
                segs.append((joiner, None, None))
            p = parts[si] if si < len(parts) else None
            segs.append((p.strip(), (ci, si), None) if p is not None else ("…", None, "pending"))
            si += 1
        elif kd == "gap":
            nxt = next((k2 for k2, _a, _b in segs_src[idx + 1:] if k2 != "gap"), None)
            g = joiner if nxt == "sent" and prev == "sent" else ""
            segs.append((g, None, None))
            if g:
                kd = "joined"
        else:  # 'nl' / 'mark' copied verbatim
            segs.append((text[s:e], None, None))
        prev = kd
    return segs


def parse_numbered(out, n):
    """'1. ...' lines -> list of n strings, or None if the numbering does not match."""
    got = {}
    for line in out.splitlines():
        m = re.match(r"^\s*(\d+)[.)、:：]\s*(.*?)\s*$", line)
        if m and 1 <= int(m.group(1)) <= n and m.group(2):
            got.setdefault(int(m.group(1)), m.group(2))
    return [got[k] for k in range(1, n + 1)] if len(got) == n else None


# --------------------------------------------------------------------------- dictionary
def norm_ipa(p):
    """ECDICT mixes old notation: Cyrillic ә, ' and . / , as stress marks -> standard IPA."""
    if not p:
        return ""
    p = p.replace("ә", "ə").replace("'", "ˈ").replace("ɡ", "g")
    p = re.sub(r"(^|(?<=\s))[.,]", "ˌ", p)
    p = re.sub(r"(?<=[^\s])[.,](?=[^\s])", "ˌ", p)
    return p


EXCHANGE = {"p": "past", "d": "past part.", "i": "-ing", "3": "3rd sing.", "r": "comparative",
            "t": "superlative", "s": "plural", "0": "lemma", "1": ""}


class Dictionary:
    """Offline ECDICT (en->zh, phonetics) + CC-CEDICT (zh->en, pinyin) in one sqlite file (build_dict.py)."""

    def __init__(self, path):
        self.db = None
        if os.path.exists(path):
            import sqlite3
            self.db = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)

    def _en(self, w):
        r = self.db.execute("SELECT word, phonetic, definition, translation, exchange FROM en WHERE word=?",
                            (w,)).fetchone()
        return dict(zip(("word", "phonetic", "definition", "translation", "exchange"), r)) if r else None

    def lookup_en(self, word):
        if not self.db:
            return None
        w = word.strip("'’-").strip()
        cands = [w, w.lower()]
        low = w.lower()
        for suf, rep in (("ies", "y"), ("es", ""), ("s", ""), ("ied", "y"), ("ed", ""), ("ed", "e"),
                         ("ing", ""), ("ing", "e"), ("ly", "")):
            if low.endswith(suf) and len(low) > len(suf) + 2:
                cands.append(low[: -len(suf)] + rep)
        e = None
        for c in cands:
            e = self._en(c)
            if e and (e["translation"] or e["definition"]):
                break
        if not e:
            return None
        forms, lemma = [], None
        for part in (e["exchange"] or "").split("/"):
            k, _, v = part.partition(":")
            if k == "0":
                lemma = v
            elif k in EXCHANGE and EXCHANGE[k] and v:
                forms.append(f"{EXCHANGE[k]} {v}")
        e["forms"] = forms
        if lemma and lemma.lower() != e["word"].lower():
            le = self._en(lemma)
            if le:
                e["lemma"] = le
        return e

    def lookup_zh_at(self, text, pos, maxlen=6):
        """Longest dictionary word in text that covers position pos -> (start, end, [entries])."""
        if not self.db:
            return None
        best = None
        for L in range(maxlen, 0, -1):
            for s in range(max(0, pos - L + 1), pos + 1):
                w = text[s:s + L]
                if len(w) < L or not all(CJK_RE.match(ch) for ch in w):
                    continue
                rows = self.db.execute("SELECT simp, trad, pinyin, en FROM zh WHERE simp=? OR trad=?",
                                       (w, w)).fetchall()
                if rows:
                    best = (s, s + L, rows)
                    break
            if best:
                break
        return best


# --------------------------------------------------------------------------- server
def _pdeathsig():
    """Child: get SIGTERM if the app dies, so no orphan server ever holds the GPU."""
    try:
        ctypes.CDLL("libc.so.6").prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:
        pass


class Server:
    def __init__(self, cfg):
        self.cfg = cfg
        self.proc = None
        self.lock = threading.Lock()
        os.makedirs(RUNTIME_DIR, exist_ok=True)
        self.log_path = os.path.join(RUNTIME_DIR, f"llama-server-{cfg['port']}.log")

    def _healthy(self):
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.cfg["port"], timeout=1)
            c.request("GET", "/health")
            ok = c.getresponse().status == 200
            c.close()
            return ok
        except Exception:
            return False

    def ensure(self, status_cb):
        """Start llama-server if needed and wait until it is ready. Runs in a worker thread."""
        with self.lock:
            if self.proc and self.proc.poll() is None and self._healthy():
                return
            if self.proc is None or self.proc.poll() is not None:
                if self._healthy():  # someone else (older instance) serves on this port
                    return
                c = self.cfg
                cmd = [
                    c["server_bin"], "-m", c["model"], "--host", "127.0.0.1", "--port", str(c["port"]),
                    "-ngl", str(c["gpu_layers"]), "-c", str(c["ctx"]), "-np", "2", "-fa", "on",
                    "--no-webui", "--reasoning", "off", "--cache-ram", "0",
                    "--sleep-idle-seconds", str(c["sleep_seconds"]),
                ]
                status_cb("Starting model…")
                env = dict(os.environ)
                env.pop("PYTHONPATH", None)
                bindir = os.path.dirname(c["server_bin"])  # ggml/llama shared libs live next to the binary
                env["LD_LIBRARY_PATH"] = bindir + (":" + env["LD_LIBRARY_PATH"] if env.get("LD_LIBRARY_PATH") else "")
                # PDEATHSIG fires when the *spawning thread* exits, so spawn from the GTK main thread
                # (lives as long as the app), not from this short-lived worker thread.
                box, done = {}, threading.Event()

                def spawn():
                    try:
                        with open(self.log_path, "w") as log:
                            box["p"] = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, env=env,
                                                        stdin=subprocess.DEVNULL, preexec_fn=_pdeathsig)
                    except Exception as e:  # noqa: BLE001
                        box["err"] = e
                    done.set()
                    return False

                if threading.current_thread() is threading.main_thread():
                    spawn()
                else:
                    GLib.idle_add(spawn)
                    done.wait(10)
                if "err" in box or "p" not in box:
                    raise RuntimeError(f"cannot start llama-server: {box.get('err', 'timeout')}")
                self.proc = box["p"]
            t0 = time.time()
            while time.time() - t0 < 120:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"llama-server exited (code {self.proc.returncode}); see {self.log_path}")
                if self._healthy():
                    return
                time.sleep(0.15)
            raise RuntimeError("llama-server did not become ready in 120 s")

    def stop(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def stream(self, system, user, on_token, cancelled, max_tokens=1024):
        self.n_req = getattr(self, "n_req", 0) + 1  # request / token counters (status bar, tests)
        body = json.dumps({
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "stream": True, "temperature": 0.2, "top_p": 0.9, "max_tokens": max_tokens,
            "chat_template_kwargs": {"enable_thinking": False},
            "timings_per_token": False,
        })
        c = http.client.HTTPConnection("127.0.0.1", self.cfg["port"], timeout=180)
        c.request("POST", "/v1/chat/completions", body, {"Content-Type": "application/json"})
        r = c.getresponse()
        if r.status != 200:
            raise RuntimeError(f"server HTTP {r.status}: {r.read()[:300]!r}")
        ntok, t0, timings = 0, time.time(), None
        try:
            for raw in r:
                if cancelled():
                    break
                line = raw.decode("utf-8", "replace").strip()
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    break
                ev = json.loads(data)
                timings = ev.get("timings") or timings
                for ch in ev.get("choices", []):
                    piece = (ch.get("delta") or {}).get("content")
                    if piece:
                        ntok += 1
                        on_token(piece)
        finally:
            c.close()
            self.n_tok = getattr(self, "n_tok", 0) + ntok
        return (timings or {}).get("predicted_per_second") or (ntok / max(time.time() - t0, 1e-3))

    def complete(self, system, user, cancelled, max_tokens=1024):
        out = []
        rate = self.stream(system, user, out.append, cancelled, max_tokens)
        return "".join(out), rate


# --------------------------------------------------------------------------- theme
# Same palette family as the Leash phone app: accent (Lime/Indigo/Amber/Rose) + background tone.
ACCENTS = {  # name: (bg on light, text on light, bg on dark, text on dark, fg on accent bg)
    "lime": ("#6FA83A", "#46731A", "#9ACD5A", "#B6E077", "#0A0C0F"),
    "indigo": ("#6670E6", "#4650C8", "#7C86F2", "#A6AEF7", "#FFFFFF"),
    "amber": ("#D4912F", "#8F5C0C", "#E0A44A", "#F0BE72", "#0A0C0F"),
    "rose": ("#D9607F", "#B03A5B", "#E0708E", "#F09AAF", "#FFFFFF"),
}
TONES = {  # name: (dark window bg, light window bg)
    "ink": ("#0B0D10", "#F7F8FA"),
    "slate": ("#232830", "#EEF1F4"),
    "forest": ("#0C2016", "#EDF4EE"),
    "navy": ("#0A1830", "#EDF1F8"),
    "plum": ("#1C0F22", "#F4EEF5"),
    "warm": ("#231A10", "#F7F1E7"),
}


def _mix(hexcol, target, amount):
    h = hexcol.lstrip("#")
    r, g, b = (int(h[i:i + 2], 16) for i in (0, 2, 4))
    t = 255 if target == "white" else 0
    r, g, b = (round(v + (t - v) * amount) for v in (r, g, b))
    return f"#{r:02X}{g:02X}{b:02X}"


BASE_CSS = """
.lingo-pane-head { padding: 2px 4px 4px 4px; }
.lingo-pane-title { font-weight: 700; font-size: 0.8em; letter-spacing: 0.06em; opacity: 0.7; }
.lingo-src, .lingo-src text { background: transparent; }
.lingo-srcbox { padding: 4px 2px; }
.lingo-card { padding: 10px 12px 8px 12px; }
.lingo-card-title { font-weight: 700; font-size: 0.8em; letter-spacing: 0.06em; opacity: 0.7; }
.lingo-body, .lingo-body text { background: transparent; }
.lingo-status { font-size: 0.85em; opacity: 0.65; }
.lingo-rows { background: transparent; }
.lingo-rows row { border-radius: 8px; }
.lingo-rows row:hover { background: alpha(var(--accent-bg-color), 0.12); }
.lingo-badge { font-size: 0.78em; padding: 1px 8px; border-radius: 9px;
               background: alpha(var(--accent-bg-color), 0.18); color: var(--accent-color); font-weight: 700; }
.lingo-count { font-size: 0.85em; opacity: 0.8; }
.lingo-dict { padding: 8px 14px 10px 14px; }
.lingo-dict-word { font-size: 1.35em; font-weight: 700; }
.lingo-dict-phon { font-size: 1.05em; opacity: 0.75; font-family: "Noto Sans", "DejaVu Sans", sans-serif; }
.lingo-dict-ctx { color: var(--accent-color); }
.lingo-dict-body { line-height: 1.35; }
.swatch { min-width: 26px; min-height: 26px; padding: 0; border-radius: 50%;
          border: 2px solid alpha(currentColor, 0.15); }
.swatch:checked { border: 3px solid var(--window-fg-color); }
.swatch-system { background: conic-gradient(#e66100, #f6d32d, #33d17a, #3584e4, #9141ac, #e66100); }
.swatch-default { background: linear-gradient(135deg, #fafafa 50%, #242424 50%); }
/* suggestion hover card: translucent, soft shadow, two text sizes, one primary action */
popover.lingo-sugpop > contents { background-color: alpha(var(--popover-bg-color), 0.86);
    border-radius: 12px; padding: 8px 8px 4px 8px; min-width: 150px;
    box-shadow: 0 6px 22px alpha(black, 0.22), 0 0 0 1px alpha(currentColor, 0.08); }
.lingo-sug-old { font-size: 0.85em; opacity: 0.6; padding: 0 6px; }
.lingo-sug-new { padding: 4px 6px; border-radius: 8px; color: var(--accent-color);
    transition: background-color 160ms ease-out; }
.lingo-sug-new:hover { background-color: alpha(var(--accent-bg-color), 0.14); }
.lingo-sug-act { font-size: 0.85em; padding: 2px 8px; min-height: 24px; opacity: 0.75; }
"""


def theme_css(cfg, dark):
    lines = []
    for name, (bl, tl, bd, td, fg) in ACCENTS.items():
        lines.append(f".swatch-{name} {{ background: {bd if dark else bl}; }}")
    for name, (d, li) in TONES.items():
        lines.append(f".swatch-{name} {{ background: {d if dark else li}; }}")
    root = []
    acc = ACCENTS.get(cfg.get("accent"))
    if acc:
        bl, tl, bd, td, fg = acc
        root += [f"--accent-bg-color: {bd if dark else bl};", f"--accent-color: {td if dark else tl};",
                 f"--accent-fg-color: {fg};"]
    tone = TONES.get(cfg.get("tone"))
    if tone:
        bg = tone[0] if dark else tone[1]
        if dark:
            view, card, head = _mix(bg, "white", 0.035), _mix(bg, "white", 0.07), _mix(bg, "white", 0.05)
            pop = _mix(bg, "white", 0.09)
        else:
            view, card, head = _mix(bg, "white", 0.6), _mix(bg, "white", 0.75), _mix(bg, "black", 0.02)
            pop = _mix(bg, "white", 0.85)
        root += [f"--window-bg-color: {bg};", f"--view-bg-color: {view};", f"--card-bg-color: {card};",
                 f"--headerbar-bg-color: {head};", f"--popover-bg-color: {pop};", f"--dialog-bg-color: {head};",
                 f"--sidebar-bg-color: {head};", f"--secondary-sidebar-bg-color: {head};"]
    if root:
        if ADW_CSS_VARS:
            lines.append(":root { " + " ".join(root) + " }")
        else:  # libadwaita < 1.6: named colors
            for r in root:
                k, v = r.rstrip(";").split(":", 1)
                lines.append(f"@define-color {k.strip().lstrip('-').replace('-', '_')} {v.strip()};")
    pt = float(cfg.get("font_size_pt", 11.5))
    # UI font first, then Simplified-Chinese CJK (otherwise Pango may pick the TC/HK variant: centred 。，)
    fam = "sans-serif"
    try:
        fam = re.sub(r"\s+[\d.]+$", "", Gtk.Settings.get_default().props.gtk_font_name or "") or fam
    except Exception:  # noqa: BLE001
        pass
    lines.append(f".lingo-text, .lingo-text text {{ font-size: {pt}pt; line-height: 1.45; "
                 f"font-family: \"{fam}\", \"Noto Sans CJK SC\", \"Source Han Sans SC\", sans-serif; }}")
    return "\n".join(lines)


ADW_CSS_VARS = (Adw.get_major_version(), Adw.get_minor_version()) >= (1, 6)


def compat_css(css):
    """var(--accent-color) -> @accent_color on libadwaita < 1.6."""
    if ADW_CSS_VARS:
        return css
    return re.sub(r"var\(--([a-z-]+)\)", lambda m: "@" + m.group(1).replace("-", "_"), css)


# --------------------------------------------------------------------------- UI
class Card(Gtk.Box):
    def __init__(self, title):
        super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.add_css_class("card")
        self.add_css_class("lingo-card")
        head = Gtk.Box(spacing=6)
        self.title = Gtk.Label(label=title, xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.title.add_css_class("lingo-card-title")
        self.spinner = Gtk.Spinner(visible=False)
        self.extra_btn = Gtk.Button(visible=False)
        self.extra_btn.add_css_class("flat")
        self.copy_btn = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy (selection + clipboard)")
        self.copy_btn.add_css_class("flat")
        for w in (self.title, self.spinner, self.extra_btn, self.copy_btn):
            head.append(w)
        self.head = head
        self.view = Gtk.TextView(editable=False, cursor_visible=False, wrap_mode=Gtk.WrapMode.WORD_CHAR,
                                 top_margin=2, bottom_margin=4, left_margin=2, right_margin=2)
        self.view.add_css_class("lingo-body")
        self.view.add_css_class("lingo-text")
        self.buf = self.view.get_buffer()
        self.buf.create_tag("dim", foreground_rgba=_rgba("rgba(128,128,128,0.9)"))
        self.buf.create_tag("bold", weight=Pango.Weight.BOLD)
        self.buf.create_tag("pending", foreground_rgba=_rgba("rgba(128,128,128,0.75)"))
        self.buf.create_tag("align")  # colour set by the window (theme)
        self.rows = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, visible=False)
        self.rows.add_css_class("lingo-rows")
        self._on_pick = None
        self.rows.connect("row-activated", lambda _lb, row: self._on_pick and self._on_pick(row.lingo_text))
        self.append(head)
        self.append(self.view)
        self.append(self.rows)
        self.clean_text = ""
        self.tail = 0
        self.ranges = []  # (start, end, align_key) for sentence highlighting

    def busy(self, on):
        self.spinner.set_spinning(on)
        self.spinner.set_visible(on)

    def show_options(self, items, on_pick):
        """items: [(english, note)] -> clickable rows; clicking copies the English only."""
        while (row := self.rows.get_row_at_index(0)) is not None:
            self.rows.remove(row)
        for en, note in items:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, margin_top=6, margin_bottom=6,
                          margin_start=4, margin_end=4)
            lab = Gtk.Label(label=en, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, selectable=False)
            lab.add_css_class("lingo-text")
            box.append(lab)
            if note:
                nl = Gtk.Label(label=note, xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR)
                nl.add_css_class("dim-label")
                nl.add_css_class("caption")
                box.append(nl)
            row = Gtk.ListBoxRow(child=box, activatable=True, tooltip_text="Click to copy this version")
            row.lingo_text = en
            self.rows.append(row)
        self._on_pick = on_pick
        self.view.set_visible(False)
        self.rows.set_visible(True)

    def set_text(self, text):
        self.view.set_visible(True)
        self.rows.set_visible(False)
        self.clean_text = text
        self.tail = len(text)
        self.ranges = []
        self.buf.set_text(text)

    def append_text(self, piece, tag=None):
        self.clean_text += piece
        if tag:
            self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), piece, tag)
        else:
            self.buf.insert(self.buf.get_end_iter(), piece)

    def begin_tail(self):
        """Start a provisional (streaming) part that replace_tail() swaps for the final segments."""
        self.tail = len(self.clean_text)

    def render(self, parts):
        """Rebuild the whole text: parts = [(text, align_key|None, tag|None)] (live updates)."""
        self.view.set_visible(True)
        self.rows.set_visible(False)
        b = self.buf
        b.set_text("")
        self.ranges, txt = [], ""
        for text, key, tag in parts:
            if not text:
                continue
            s = len(txt)
            if tag:
                b.insert_with_tags_by_name(b.get_end_iter(), text, tag)
            else:
                b.insert(b.get_end_iter(), text)
            txt += text
            if key is not None and text.strip():
                self.ranges.append((s, s + len(text.rstrip()), key))
        self.clean_text = txt
        self.tail = len(txt)

    def replace_tail(self, segs):
        """segs: [(text, align_key|None)]"""
        b = self.buf
        b.delete(b.get_iter_at_offset(self.tail), b.get_end_iter())
        self.clean_text = self.clean_text[: self.tail]
        for text, key in segs:
            s = len(self.clean_text)
            b.insert(b.get_end_iter(), text)
            self.clean_text += text
            if key is not None and text.strip():
                self.ranges.append((s, s + len(text.rstrip()), key))
        self.tail = len(self.clean_text)


def _rgba(s):
    c = Gdk.RGBA()
    c.parse(s)
    return c


class LingoWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        cfg = app.cfg
        super().__init__(application=app, title="Lingo", default_width=cfg["win_w"], default_height=cfg["win_h"])
        self.app = app
        self.set_size_request(380, 320)
        self.connect("close-request", self._on_close)

        # ---- header
        header = Adw.HeaderBar()
        self.mode_badge = Gtk.Label(label="")
        self.mode_badge.add_css_class("lingo-badge")
        title_box = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        tl = Gtk.Label(label="Lingo")
        tl.add_css_class("title")
        title_box.append(tl)
        title_box.append(self.mode_badge)
        header.set_title_widget(title_box)
        paste_btn = Gtk.Button(icon_name="edit-paste-symbolic", tooltip_text="Use current selection (Ctrl+R)")
        paste_btn.connect("clicked", lambda *_: self.grab_selection())
        run_btn = Gtk.Button(icon_name="media-playback-start-symbolic", tooltip_text="Update now")
        run_btn.connect("clicked", lambda *_: self.run())
        header.pack_start(paste_btn)
        header.pack_start(run_btn)

        # main menu: text-size control on top (like GNOME Text Editor), then actions
        menu = Gio.Menu()
        zitem = Gio.MenuItem.new(None, None)
        zitem.set_attribute_value("custom", GLib.Variant.new_string("zoom"))
        sec = Gio.Menu()
        sec.append_item(zitem)
        menu.append_section(None, sec)
        sec = Gio.Menu()
        sec.append("Preferences", "app.prefs")
        sec.append("Stop model now (free GPU)", "app.stop-model")
        sec.append("Keyboard shortcuts", "app.shortcuts")
        sec.append("About Lingo", "app.about")
        menu.append_section(None, sec)
        pop = Gtk.PopoverMenu.new_from_model(menu)
        zbox = Gtk.Box(spacing=6, margin_start=6, margin_end=6, halign=Gtk.Align.CENTER)
        zminus = Gtk.Button(icon_name="zoom-out-symbolic", tooltip_text="Smaller text (Ctrl+−)")
        zplus = Gtk.Button(icon_name="zoom-in-symbolic", tooltip_text="Larger text (Ctrl++)")
        self.zoom_label = Gtk.Button(label="", tooltip_text="Reset text size (Ctrl+0)")
        for w in (zminus, self.zoom_label, zplus):
            w.add_css_class("flat")
        self.zoom_label.set_size_request(90, -1)
        zminus.connect("clicked", lambda *_: app.zoom(-1))
        zplus.connect("clicked", lambda *_: app.zoom(+1))
        self.zoom_label.connect("clicked", lambda *_: app.zoom(0))
        for w in (zminus, self.zoom_label, zplus):
            zbox.append(w)
        pop.add_child(zbox, "zoom")
        menu_btn = Gtk.MenuButton(icon_name="open-menu-symbolic", popover=pop, tooltip_text="Menu")
        header.pack_end(menu_btn)
        self.style_dd = Gtk.DropDown.new_from_strings(STYLES)
        self.style_dd.set_tooltip_text("Target style")
        self.style_dd.set_selected(STYLES.index(cfg["style"]) if cfg["style"] in STYLES else 0)
        self.style_dd.connect("notify::selected", lambda dd, _p: self._header_choice("style", STYLES[dd.get_selected()]))
        header.pack_end(self.style_dd)
        self.mode_dd = Gtk.DropDown.new_from_strings([m[1] for m in MODES])
        self.mode_dd.set_tooltip_text("What to do (Auto detects English / Chinese)")
        mkeys = [m[0] for m in MODES]
        self.mode_dd.set_selected(mkeys.index(cfg["mode"]) if cfg.get("mode") in mkeys else 0)
        self.mode_dd.connect("notify::selected", lambda dd, _p: self._header_choice("mode", mkeys[dd.get_selected()]))
        header.pack_end(self.mode_dd)

        # ---- left pane: input (corrections shown in place)
        self.src = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, top_margin=10, bottom_margin=10,
                                left_margin=12, right_margin=12, vexpand=True)
        self.src.add_css_class("lingo-src")
        self.src.add_css_class("lingo-text")
        self.src_buf = self.src.get_buffer()
        b = self.src_buf
        b.create_tag("ins")
        b.create_tag("del", strikethrough=True)
        b.create_tag("gap")
        b.create_tag("rej", underline=Pango.Underline.SINGLE)  # colour set in _retheme_tags
        b.create_tag("rejmark")
        b.create_tag("busy")
        b.create_tag("hover")
        b.create_tag("align")
        b.create_tag("sug", underline=Pango.Underline.ERROR)  # colour set in _retheme_tags
        b.create_tag("sughl")
        self._prog = False  # True while the app itself rewrites the buffer
        b.connect("insert-text", self._on_src_insert)
        b.connect("delete-range", self._on_src_delete)
        src_scroll = Gtk.ScrolledWindow(child=self.src, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        src_frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        src_frame.add_css_class("card")
        src_frame.append(src_scroll)

        lhead = Gtk.Box(spacing=6, height_request=38)
        lhead.add_css_class("lingo-pane-head")
        self.left_title = Gtk.Label(label="YOUR TEXT", xalign=0)
        self.left_title.add_css_class("lingo-pane-title")
        self.edit_count = Gtk.Label(label="", xalign=0, hexpand=True, ellipsize=Pango.EllipsizeMode.END)
        self.edit_count.add_css_class("lingo-count")
        self.left_spinner = Gtk.Spinner(visible=False)
        self.grammar_box = Gtk.Box(spacing=6, valign=Gtk.Align.CENTER,
                                   tooltip_text="Grammar correction on / off for English input")
        gl = Gtk.Label(label="Grammar")
        gl.add_css_class("lingo-count")
        self.grammar_sw = Gtk.Switch(active=bool(cfg["correct"]), valign=Gtk.Align.CENTER)
        self.grammar_sw.connect("notify::active", self._on_grammar)
        self.grammar_box.append(gl)
        self.grammar_box.append(self.grammar_sw)
        self.undo_all_btn = Gtk.Button(icon_name="edit-clear-all-symbolic", tooltip_text="Dismiss all suggestions")
        self.redo_all_btn = Gtk.Button(icon_name="object-select-symbolic", tooltip_text="Accept all suggestions")
        self.accept_btn = Gtk.Button(visible=False)  # kept for layout code; not used since live mode
        self.left_copy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy your text")
        for w in (self.undo_all_btn, self.redo_all_btn, self.accept_btn, self.left_copy):
            w.add_css_class("flat")
        self.undo_all_btn.connect("clicked", lambda *_: self.dismiss_all())
        self.redo_all_btn.connect("clicked", lambda *_: self.accept_all())
        self.left_copy.connect("clicked", lambda *_: self.copy(self.left_text()))
        for w in (self.left_title, self.edit_count, self.left_spinner, self.grammar_box, self.undo_all_btn,
                  self.redo_all_btn, self.accept_btn, self.left_copy):
            lhead.append(w)
        left = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        left.append(lhead)
        left.append(src_frame)

        # ---- right pane: results (no section titles: the pane header says what it is)
        self.card_main = Card("")
        self.card_alt = Card("REWRITES · click one to copy")
        self.card_main.copy_btn.connect("clicked", lambda *_: self.copy(self.card_main.clean_text))
        self.card_alt.copy_btn.set_visible(False)
        rbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10, margin_bottom=4)
        for c in (self.card_main, self.card_alt):
            rbox.append(c)
        self.right_hint = Gtk.Label(wrap=True, xalign=0, margin_top=24, margin_start=8, margin_end=8)
        self.right_hint.add_css_class("dim-label")
        rbox.append(self.right_hint)
        rscroll = Gtk.ScrolledWindow(child=rbox, vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.rscroll = rscroll
        rhead = Gtk.Box(spacing=6, height_request=38)
        rhead.add_css_class("lingo-pane-head")
        self.right_title = Gtk.Label(label="RESULT", xalign=0, hexpand=True)
        self.right_title.add_css_class("lingo-pane-title")
        rhead.append(self.right_title)
        self.rewrite_btn = Gtk.Button(tooltip_text="Generate 3 alternative versions (formal / concise / natural)")
        rw = Gtk.Box(spacing=6)
        rw.append(Gtk.Image(icon_name="document-edit-symbolic"))
        rw.append(Gtk.Label(label="Rewrite"))
        self.rewrite_btn.set_child(rw)
        self.rewrite_btn.add_css_class("flat")
        self.rewrite_btn.connect("clicked", lambda *_: self.run_alts())
        rhead.append(self.rewrite_btn)
        # the main result card has no header row: its spinner + copy live in the pane header
        self.right_spinner = Gtk.Spinner(visible=False)
        rcopy = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy translation (Ctrl+2)")
        rcopy.add_css_class("flat")
        rcopy.connect("clicked", lambda *_: self.copy(self.card_main.clean_text))
        rhead.insert_child_after(self.right_spinner, self.right_title)
        rhead.append(rcopy)
        self.card_main.head.set_visible(False)
        self.card_main.spinner = self.right_spinner
        right = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        right.append(rhead)
        right.append(rscroll)
        self.dict_panel = self._build_dict_panel()  # dictionary sits under the results, left text keeps its height
        right.append(self.dict_panel)

        self.paned = Gtk.Paned(start_child=left, end_child=right, shrink_start_child=False,
                               shrink_end_child=False, wide_handle=False, margin_start=12, margin_end=12,
                               margin_top=4, vexpand=True)
        left.set_margin_end(6)
        right.set_margin_start(6)
        self.left_box, self.right_box = left, right

        self.status = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.END, margin_start=14, margin_end=14,
                                margin_top=4, margin_bottom=6)
        self.status.add_css_class("lingo-status")
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        outer.append(self.paned)
        outer.append(self.status)
        self.toasts = Adw.ToastOverlay(child=outer)
        tv = Adw.ToolbarView(content=self.toasts)
        tv.add_top_bar(header)
        self.set_content(tv)

        # narrow window -> stacked (top/bottom) panes
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse("max-width: 720sp"))
        bp.connect("apply", lambda *_: self._set_narrow(True))
        bp.connect("unapply", lambda *_: self._set_narrow(False))
        self.add_breakpoint(bp)
        self._narrow = False
        self._pane_size = -1
        self._placing = False
        self.apply_layout()
        self.paned.add_tick_callback(self._pane_tick)

        # ---- input handling
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        if os.environ.get("LINGO_TEST"):  # tests pop up windows while the user may be typing elsewhere
            swallow = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
            swallow.connect("key-pressed", lambda *a: print(f"lingo: test ignored key {a[1]}", flush=True) or True)
            self.add_controller(swallow)
        # Ctrl + mouse wheel anywhere in the window = text size
        wheel = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL,
                                          propagation_phase=Gtk.PropagationPhase.CAPTURE)
        wheel.connect("scroll", self._on_wheel)
        self.add_controller(wheel)
        srckeys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        srckeys.connect("key-pressed", self._on_src_key)
        self.src.add_controller(srckeys)
        click = Gtk.GestureClick(button=1)
        click.connect("released", self._on_src_click)
        self.src.add_controller(click)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_src_motion)
        motion.connect("leave", lambda *_: self._align_clear())
        self.src.add_controller(motion)
        rv = self.card_main.view
        rclick = Gtk.GestureClick(button=1)
        rclick.connect("released", lambda g, n, x, y: n == 2 and self.lookup_at(rv, x, y))
        rv.add_controller(rclick)
        rmotion = Gtk.EventControllerMotion()
        rmotion.connect("motion", self._on_right_motion)
        rmotion.connect("leave", lambda *_: self._align_clear())
        rv.add_controller(rmotion)
        self.paned.connect("notify::position", self._on_pane_moved)

        self.gen = 0
        self.fgen = 0
        self.mode = "en"
        self.doc = None        # unused since live mode (kept for old helpers)
        self.review = False    # always False since live mode: the left text is plain, suggestions are underlines
        self.ranges = []
        self.offmap = []
        self.units = {}        # align key -> (start, end) in the left text
        self.src_plain = True
        self._align_key = None
        self._hover = None
        self._last_toggle = None
        # live engine
        self.sugs = []         # {'ms','me' (marks), 'a' old, 'b' new, 'sent', 'F', 'rs','re'}
        self.dismissed = set() # (sentence, old, new)
        self.tcache = {}       # (prompt key, sentence) -> translation
        self.ccache = {}       # (prompt key, chunk) -> translation text (model merged sentences)
        self.fcache = {}       # (prompt key, sentence) -> corrected sentence
        self.rchunks, self.rkind = [], None
        self._rprev = {}       # chunk index -> last translated text (shown dim while it updates)
        self._live_id = self._gram_id = self._hover_id = self._hide_id = self._rrender_id = 0
        self._last_edit = 0.0
        self._last_text = None
        self._live_ready = False
        self._busy = set()
        self._t_run = None
        self._build_sug_popover()
        self._retheme_tags()
        self._reset_right("en")
        self._update_left_head()
        self.status.set_text(f"{cfg['model_label']} · local · select text and press the hotkey")

    # --------------------------------------------------------------- layout / theme
    def _set_narrow(self, narrow):
        self._narrow = narrow
        self.mode_badge.set_visible(not narrow)
        self.apply_layout()

    def apply_layout(self):
        lay = self.app.cfg.get("layout", "side")
        stacked = lay == "stacked" or (lay == "auto" and self._narrow)
        o = Gtk.Orientation.VERTICAL if stacked else Gtk.Orientation.HORIZONTAL
        if self.paned.get_orientation() != o:
            self.paned.set_orientation(o)
        self.left_box.set_margin_end(0 if stacked else 6)
        self.right_box.set_margin_start(0 if stacked else 6)
        self.left_box.set_margin_bottom(6 if stacked else 0)
        self.right_box.set_margin_top(6 if stacked else 0)
        self._pane_size = -1  # tick callback re-places the divider

    def _pane_frac_now(self):
        stacked = self.paned.get_orientation() == Gtk.Orientation.VERTICAL
        return 0.5 if stacked else float(getattr(self, "_pane_frac", None) or self.app.cfg.get("pane_frac", 0.56))

    def _pane_tick(self, paned, _clock):
        """Keep the split proportional: re-place the divider whenever the pane size changes."""
        stacked = paned.get_orientation() == Gtk.Orientation.VERTICAL
        size = paned.get_height() if stacked else paned.get_width()
        if size > 1 and size != self._pane_size:
            self._pane_size = size
            self._placing = True
            paned.set_position(int(size * min(max(self._pane_frac_now(), 0.2), 0.8)))
            self._placing = False
        return True

    def _on_pane_moved(self, *_):
        if getattr(self, "_placing", True) or self.paned.get_orientation() == Gtk.Orientation.VERTICAL:
            return
        w = self.paned.get_width()
        if w > 100 and w == self._pane_size:  # a user drag (size unchanged)
            self._pane_frac = self.paned.get_position() / w

    def _retheme_tags(self):
        dark = Adw.StyleManager.get_default().get_dark()
        t = self.src_buf.get_tag_table()
        t.lookup("ins").set_property("background-rgba", _rgba("rgba(46,194,126,0.30)" if dark else "rgba(46,194,126,0.26)"))
        t.lookup("ins").set_property("foreground-rgba", _rgba("#8ff0a4" if dark else "#0b6b38"))
        t.lookup("del").set_property("foreground-rgba", _rgba("#ff8a80" if dark else "#c01c28"))
        t.lookup("rej").set_property("underline-rgba", _rgba("rgba(150,150,150,0.8)"))
        t.lookup("rejmark").set_property("foreground-rgba", _rgba("rgba(150,150,150,0.9)"))
        t.lookup("busy").set_property("background-rgba", _rgba("rgba(120,160,255,0.13)"))
        t.lookup("hover").set_property("underline", Pango.Underline.DOUBLE)
        acc = ACCENTS.get(self.app.cfg.get("accent"))
        col = (acc[2] if dark else acc[0]) if acc else ("#78aeed" if dark else "#3584e4")
        for buf in (self.src_buf, self.card_main.buf):
            tag = buf.get_tag_table().lookup("align")
            c = _rgba(col)
            c.alpha = 0.28 if dark else 0.22
            tag.set_property("background-rgba", c)
        red = "#ff5c4d" if dark else "#d0161f"
        t.lookup("sug").set_property("underline-rgba", _rgba(red))
        tint = _rgba(red)
        tint.alpha = 0.30 if dark else 0.18   # always-on tint: easy to spot while reading
        t.lookup("sug").set_property("background-rgba", tint)
        hl = _rgba(red)
        hl.alpha = 0.48 if dark else 0.32     # hovered suggestion
        t.lookup("sughl").set_property("background-rgba", hl)

    # --------------------------------------------------------------- helpers
    def _reset_right(self, mode):
        names = {"en": "Polish English", "zh": "中文 → English", "en2zh": "English → 中文"}
        self.mode_badge.set_text(names.get(mode, ""))
        for c in (self.card_main, self.card_alt):
            c.set_visible(False)
            c.busy(False)
            c.extra_btn.set_visible(False)
            c.set_text("")
        self.right_hint.set_visible(False)
        if mode == "zh" or mode == "en2zh" or self.app.cfg["meaning"]:
            self.card_main.set_visible(True)
        self.right_title.set_text("ENGLISH" if mode == "zh" else "中文")
        self.rewrite_btn.set_visible(mode in ("en", "zh", "en2zh"))
        self._align_clear()

    def _update_left_head(self):
        n = len(self.sugs)
        for w in (self.undo_all_btn, self.redo_all_btn):
            w.set_visible(n > 0)
        self.accept_btn.set_visible(False)
        self.grammar_box.set_visible(self.mode in ("en", "en2zh"))
        checking = "f" in self._busy
        if n:
            self.edit_count.set_text(f"{n} suggestion{'s' if n > 1 else ''}" + (" · checking…" if checking else ""))
        elif checking:
            self.edit_count.set_text("checking…")
        elif self.mode == "en" and self.app.cfg["correct"] and self._last_text:
            self.edit_count.set_text("✓")
        else:
            self.edit_count.set_text("")
        self.left_title.set_text("YOUR TEXT")

    def _header_choice(self, key, value):
        """Style / mode dropdowns: remember the choice across restarts, then re-run."""
        if self.app.cfg.get(key) != value:
            self.app.cfg[key] = value
            save_config(self.app.cfg)
        self.run()

    def _on_grammar(self, sw, _p):
        cfg = self.app.cfg
        if cfg["correct"] == sw.get_active():
            return
        cfg["correct"] = sw.get_active()
        save_config(cfg)
        if not cfg["correct"]:
            self._clear_sugs()
        self.run()

    def _on_wheel(self, ctl, _dx, dy):
        if not (ctl.get_current_event_state() & Gdk.ModifierType.CONTROL_MASK) or dy == 0:
            return False
        self.app.zoom(-1 if dy > 0 else +1)
        return True

    def _on_key(self, _c, keyval, _code, state):
        """In-app shortcuts come only from cfg["shortcuts"] (empty by default)."""
        spec = self.app.cfg.get("shortcuts") or {}
        key = json.dumps(spec, sort_keys=True)
        if getattr(self, "_keymap_src", None) != key:
            self._keymap, self._keymap_src = parse_shortcuts(spec), key
        if not self._keymap:
            return False
        action = self._keymap.get((Gdk.keyval_to_lower(keyval), int(state & _SHORTCUT_MODS)))
        if action is None:
            return False
        if action == "hide":
            if self.dict_panel.get_reveal_child():
                self.dict_panel.set_reveal_child(False)
            else:
                self.close()
        elif action == "run":
            self.run()
        elif action == "zoom_in":
            self.app.zoom(+1)
        elif action == "zoom_out":
            self.app.zoom(-1)
        elif action == "zoom_reset":
            self.app.zoom(0)
        elif action == "grab":
            self.grab_selection()
        elif action == "commit":
            self.accept_all()
        elif action == "copy_main":
            self.copy(self.left_text() if self.mode == "en" else self.card_main.clean_text)
        elif action == "copy_second":
            self.copy(self.card_main.clean_text)
        elif action == "prefs":
            self.app.show_prefs()
        return True

    def _on_close(self, *_):
        if os.environ.get("LINGO_TEST"):
            print("lingo: window hidden", flush=True)
        self.gen += 1          # cancel running generations
        self.app.remember_window(self)
        self.set_visible(False)
        self.app.touch()
        return True            # keep the app alive (holds selection, warm model)

    def toast(self, msg):
        self.toasts.add_toast(Adw.Toast(title=msg, timeout=2))

    def copy(self, text):
        text = (text or "").strip()
        if not text:
            return
        d = self.get_display()
        d.get_clipboard().set(text)
        d.get_primary_clipboard().set(text)
        # Wayland only honours selection changes from the focused client; wl-copy is focus-independent
        # and keeps serving the text after Lingo hides/exits.
        for extra in (["--primary"], []):
            try:
                subprocess.Popen(["wl-copy", *extra, "--", text], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            except FileNotFoundError:
                break
        if os.environ.get("LINGO_TEST"):
            print(f"lingo: copied: {text[:80]!r}", flush=True)
        self.toast("Copied — middle-click or Ctrl+V to paste")
        if self.app.cfg["hide_after_copy"] and not os.environ.get("LINGO_TEST"):
            GLib.timeout_add(450, lambda: (self.close(), False)[1])

    def src_text(self):
        b = self.src_buf
        return b.get_text(b.get_start_iter(), b.get_end_iter(), False)

    def left_text(self):
        return self.src_text()

    # --------------------------------------------------------------- suggestions (Grammarly-style underlines)
    def _iter_at(self, view, x, y):
        bx, by = view.window_to_buffer_coords(Gtk.TextWindowType.WIDGET, int(x), int(y))
        ok, it = view.get_iter_at_location(bx, by)
        return it if ok else None

    def _build_sug_popover(self):
        """One translucent hover card, re-used for every suggestion."""
        pop = Gtk.Popover(has_arrow=False, autohide=False, position=Gtk.PositionType.BOTTOM)
        pop.add_css_class("lingo-sugpop")
        pop.set_parent(self.src)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        self.sug_old = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
        self.sug_old.add_css_class("lingo-sug-old")
        self.sug_new = Gtk.Button(focusable=False, tooltip_text="Click to accept")
        self.sug_new.add_css_class("flat")
        self.sug_new.add_css_class("lingo-sug-new")
        self.sug_new_lab = Gtk.Label(xalign=0, wrap=True, max_width_chars=48)
        self.sug_new.set_child(self.sug_new_lab)
        self.sug_new.connect("clicked", lambda *_: self._sug_shown and self.accept_sug(self._sug_shown))
        row = Gtk.Box(spacing=2)
        dis = Gtk.Button(label="Dismiss", focusable=False)
        dis.add_css_class("flat")
        dis.add_css_class("lingo-sug-act")
        dis.connect("clicked", lambda *_: self._sug_shown and self.dismiss_sug(self._sug_shown))
        self.sug_all = Gtk.Button(focusable=False)
        self.sug_all.add_css_class("flat")
        self.sug_all.add_css_class("lingo-sug-act")
        self.sug_all.connect("clicked", lambda *_: self.accept_all())
        row.append(dis)
        row.append(self.sug_all)
        for w in (self.sug_old, self.sug_new, row):
            box.append(w)
        pop.set_child(box)
        m = Gtk.EventControllerMotion()
        m.connect("enter", lambda *_: self._cancel_hide())
        m.connect("leave", lambda *_: self._schedule_hide())
        pop.add_controller(m)
        self.sug_pop = pop
        self._sug_shown = None

    def _sug_range(self, sug):
        b = self.src_buf
        return b.get_iter_at_mark(sug["ms"]), b.get_iter_at_mark(sug["me"])

    def _sug_at(self, off):
        for sug in self.sugs:
            s, e = self._sug_range(sug)
            if s.get_offset() <= off < e.get_offset():
                return sug
        return None

    def _add_sug(self, base, rs, re_, old, new, sent, fixed):
        b = self.src_buf
        s, e = b.get_iter_at_offset(base + rs), b.get_iter_at_offset(base + re_)
        if b.get_text(s, e, False) != old:
            return
        ms = b.create_mark(None, s, False)   # typing just before / after the word stays outside it
        me = b.create_mark(None, e, True)
        b.apply_tag_by_name("sug", s, e)
        self.sugs.append({"ms": ms, "me": me, "a": old, "b": new, "sent": sent, "F": fixed, "rs": rs, "re": re_})

    def _remove_sug(self, sug):
        b = self.src_buf
        if sug in self.sugs:
            self.sugs.remove(sug)
        s, e = self._sug_range(sug)
        b.remove_tag_by_name("sug", s, e)
        b.remove_tag_by_name("sughl", s, e)
        b.delete_mark(sug["ms"])
        b.delete_mark(sug["me"])
        if self._sug_shown is sug:
            self._hide_pop()

    def _clear_sugs(self):
        for sug in list(self.sugs):
            self._remove_sug(sug)
        b = self.src_buf
        b.remove_tag_by_name("sug", b.get_start_iter(), b.get_end_iter())
        self._hide_pop()
        self._update_left_head()

    def _sugs_for_sentence(self, base, sent, fpk):
        """(Re)create the underlines of one sentence from the correction cache."""
        fixed = self.fcache.get((fpk, sent))
        if fixed is None or fixed == sent:
            return
        for rs, re_, old, new in sug_hunks(sent, fixed):
            if (sent, old, new) not in self.dismissed:
                self._add_sug(base, rs, re_, old, new, sent, fixed)

    def accept_sug(self, sug, refresh=True):
        s, e = self._sug_range(sug)
        b = self.src_buf
        if b.get_text(s, e, False) != sug["a"]:
            self._remove_sug(sug)
            return
        sent = sug["sent"]
        newsent = sent[:sug["rs"]] + sug["b"] + sent[sug["re"]:]
        fpk = self._prompt_key("fix", STYLES[self.style_dd.get_selected()])
        self.fcache.setdefault((fpk, newsent), sug["F"])  # remaining suggestions of the sentence still apply
        self._remove_sug(sug)
        self._prog = True
        b.begin_user_action()                            # Ctrl+Z undoes an accept
        s, e = b.get_iter_at_offset(s.get_offset()), b.get_iter_at_offset(e.get_offset())
        off = s.get_offset()
        b.delete(s, e)
        b.insert(b.get_iter_at_offset(off), sug["b"])
        b.end_user_action()
        self._prog = False
        if refresh:
            self.schedule_live(delay=80, typing=False)

    def accept_all(self):
        fpk = self._prompt_key("fix", STYLES[self.style_dd.get_selected()])
        for sug in sorted(self.sugs, key=lambda q: -self._sug_range(q)[0].get_offset()):
            self.fcache[(fpk, sug["F"])] = sug["F"]
            self.accept_sug(sug, refresh=False)
        self._update_left_head()
        self.schedule_live(delay=80, typing=False)

    def dismiss_sug(self, sug):
        self.dismissed.add((sug["sent"], sug["a"], sug["b"]))
        self._remove_sug(sug)
        self._update_left_head()

    def dismiss_all(self):
        for sug in list(self.sugs):
            self.dismissed.add((sug["sent"], sug["a"], sug["b"]))
            self._remove_sug(sug)
        self._update_left_head()

    # hover card
    def _show_pop(self, sug):
        self._hover_id = 0
        if sug not in self.sugs:
            return False
        s, e = self._sug_range(sug)
        esc = GLib.markup_escape_text
        old, new = sug["a"].strip(), sug["b"].strip()
        self.sug_old.set_markup(f"<s>{esc(old)}</s>" if old else "")
        self.sug_new_lab.set_markup(f"<b>{esc(new)}</b>" if new else f"<b>Remove</b> “{esc(old)}”")
        n = len(self.sugs)
        self.sug_all.set_label(f"Accept all ({n})")
        self.sug_all.set_visible(n > 1)
        r1, r2 = self.src.get_iter_location(s), self.src.get_iter_location(e)
        x1, y1 = self.src.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, r1.x, r1.y)
        x2, _y = self.src.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, r2.x, r2.y)
        rect = Gdk.Rectangle()
        rect.x, rect.y = x1, y1
        rect.width = max(8, x2 - x1) if r2.y == r1.y else 40
        rect.height = r1.height
        self.sug_pop.set_pointing_to(rect)
        b = self.src_buf
        b.remove_tag_by_name("sughl", b.get_start_iter(), b.get_end_iter())
        b.apply_tag_by_name("sughl", s, e)
        self._sug_shown = sug
        self.sug_pop.popup()
        return False

    def _hide_pop(self):
        self._cancel_hide()
        if self._sug_shown is not None:
            b = self.src_buf
            b.remove_tag_by_name("sughl", b.get_start_iter(), b.get_end_iter())
        self._sug_shown = None
        if self.sug_pop.get_visible():
            self.sug_pop.popdown()
        return False

    def _schedule_hide(self):
        if not self._hide_id:
            self._hide_id = GLib.timeout_add(380, lambda: (setattr(self, "_hide_id", 0), self._hide_pop())[1])

    def _cancel_hide(self):
        if self._hide_id:
            GLib.source_remove(self._hide_id)
            self._hide_id = 0

    def _on_src_click(self, gesture, n, x, y):
        it = self._iter_at(self.src, x, y)
        if n == 2:
            self.lookup_at(self.src, x, y)
            return
        sug = self._sug_at(it.get_offset()) if it is not None else None
        if sug is not None:
            if self._hover_id:
                GLib.source_remove(self._hover_id)
                self._hover_id = 0
            self._show_pop(sug)

    def _on_src_motion(self, _c, x, y):
        it = self._iter_at(self.src, x, y)
        sug = self._sug_at(it.get_offset()) if it is not None else None
        if sug is not None:
            self._cancel_hide()
            if sug is not self._sug_shown and not self._hover_id:
                self._hover_id = GLib.timeout_add(200, self._show_pop, sug)
        else:
            if self._hover_id:
                GLib.source_remove(self._hover_id)
                self._hover_id = 0
            if self._sug_shown is not None:
                self._schedule_hide()
        self.src.set_cursor_from_name("pointer" if sug is not None else "text")
        self._align_show(self._key_for_orig(it.get_offset()) if it else None)

    def _on_src_key(self, _c, keyval, _code, state):
        return False

    # user edits
    def _set_src_text(self, text):
        """Programmatic replace of the left text (not a user edit)."""
        self._prog = True
        self._clear_sugs()
        b = self.src_buf
        b.begin_irreversible_action()
        b.set_text(text)
        b.end_irreversible_action()
        self._prog = False

    def _on_src_insert(self, buf, it, text, _n):
        """User typing / pasting / middle-click / drop into the left pane."""
        if not self._prog:
            GLib.idle_add(self._after_user_edit)

    def _on_src_delete(self, buf, start, end):
        if not self._prog:
            GLib.idle_add(self._after_user_edit)

    def _after_user_edit(self):
        b = self.src_buf
        for sug in list(self.sugs):  # an edit inside an underlined word removes that suggestion
            s, e = self._sug_range(sug)
            if b.get_text(s, e, False) != sug["a"]:
                self._remove_sug(sug)
        if self.units:  # sentence links are stale until the next update
            self.units = {}
            self._align_clear()
        self._update_left_head()
        self.schedule_live()
        return False

    # --------------------------------------------------------------- sentence highlighting (left <-> right)
    def _buf_to_orig(self, o):
        return o

    def _orig_to_buf(self, o):
        return o

    def _key_for_orig(self, o):
        """Finest unit that the right pane has a range for and that contains original offset o."""
        if o < 0 or not self.units:
            return None
        have = {k for _s, _e, k in self.card_main.ranges}
        best = None
        for k, (s, e) in self.units.items():
            if k in have and s <= o < e and (best is None or k[1] >= 0):
                best = k
        return best

    def _on_right_motion(self, _c, x, y):
        it = self._iter_at(self.card_main.view, x, y)
        key = None
        if it is not None:
            o = it.get_offset()
            for s, e, k in self.card_main.ranges:
                if s <= o < e:
                    key = k
                    break
        self._align_show(key)

    def _align_clear(self):
        self._align_key = None
        for buf in (self.src_buf, self.card_main.buf):
            buf.remove_tag_by_name("align", buf.get_start_iter(), buf.get_end_iter())

    def _align_show(self, key):
        if key == self._align_key:
            return
        self._align_clear()
        if key is None or key not in self.units:
            return
        self._align_key = key
        s, e = self.units[key]
        bs, be = self._orig_to_buf(s), self._orig_to_buf(max(s, e - 1)) + 1
        b = self.src_buf
        b.apply_tag_by_name("align", b.get_iter_at_offset(bs), b.get_iter_at_offset(be))
        rb = self.card_main.buf
        for rs, re_, k in self.card_main.ranges:
            if k == key:
                rb.apply_tag_by_name("align", rb.get_iter_at_offset(rs), rb.get_iter_at_offset(re_))

    # --------------------------------------------------------------- dictionary (double click)
    def _build_dict_panel(self):
        rev = Gtk.Revealer(transition_type=Gtk.RevealerTransitionType.SLIDE_UP, reveal_child=False)
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, margin_top=6, margin_bottom=2)
        card.add_css_class("card")
        card.add_css_class("lingo-dict")
        head = Gtk.Box(spacing=10)
        self.dict_word = Gtk.Label(xalign=0, selectable=True)
        self.dict_word.add_css_class("lingo-dict-word")
        self.dict_phon = Gtk.Label(xalign=0, selectable=True)
        self.dict_phon.add_css_class("lingo-dict-phon")
        self.dict_ctx_spin = Gtk.Spinner(visible=False)
        sp = Gtk.Box(hexpand=True)
        say = Gtk.Button(icon_name="audio-speakers-symbolic", tooltip_text="Pronounce", valign=Gtk.Align.CENTER)
        say.add_css_class("flat")
        say.connect("clicked", lambda *_: self._speak())
        self.dict_say = say
        cp = Gtk.Button(icon_name="edit-copy-symbolic", tooltip_text="Copy word", valign=Gtk.Align.CENTER)
        cp.add_css_class("flat")
        cp.connect("clicked", lambda *_: self.copy(self.dict_word.get_text()))
        close = Gtk.Button(icon_name="window-close-symbolic", tooltip_text="Close (Esc)", valign=Gtk.Align.CENTER)
        close.add_css_class("flat")
        close.connect("clicked", lambda *_: self.dict_panel.set_reveal_child(False))
        for w in (self.dict_word, self.dict_phon, self.dict_ctx_spin, sp, say, cp, close):
            head.append(w)
        self.dict_ctx = Gtk.Label(xalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR, visible=False,
                                  selectable=True)
        self.dict_ctx.add_css_class("lingo-dict-ctx")
        self.dict_body = Gtk.Label(xalign=0, yalign=0, wrap=True, wrap_mode=Pango.WrapMode.WORD_CHAR,
                                   selectable=True)
        self.dict_body.add_css_class("lingo-dict-body")
        body_scroll = Gtk.ScrolledWindow(child=self.dict_body, hscrollbar_policy=Gtk.PolicyType.NEVER,
                                         propagate_natural_height=True, max_content_height=220)
        card.append(head)
        card.append(self.dict_ctx)
        card.append(body_scroll)
        rev.set_child(card)
        return rev

    def _word_at(self, view, x, y):
        """-> (word, sentence) at a point of a text view; CJK uses longest dictionary match."""
        it = self._iter_at(view, x, y)
        if it is None:
            return None, ""
        buf = view.get_buffer()
        text = buf.get_text(buf.get_start_iter(), buf.get_end_iter(), True)
        o = it.get_offset()
        if o >= len(text):
            return None, ""
        ch = text[o]
        if CJK_RE.match(ch) and not re.match(r"[\u3000-\u303f\uff00-\uffef]", ch):
            hit = self.app.dict.lookup_zh_at(text, o)
            s, e = (hit[0], hit[1]) if hit else (o, o + 1)
        elif re.match(r"[A-Za-z]", ch):
            s = e = o
            while s > 0 and re.match(r"[A-Za-z'’\-]", text[s - 1]):
                s -= 1
            while e < len(text) and re.match(r"[A-Za-z'’\-]", text[e]):
                e += 1
        else:
            return None, ""
        word = text[s:e].strip("'’-")
        for ss, ee in split_sentences(text):
            if ss <= o < ee:
                return word, text[ss:ee].strip()
        return word, ""

    def lookup_at(self, view, x, y):
        word, sentence = self._word_at(view, x, y)
        if word:
            self.show_dict(word, sentence)

    def show_dict(self, word, sentence=""):
        d = self.app.dict
        esc = GLib.markup_escape_text
        self.dict_word.set_text(word)
        self.dict_ctx.set_visible(False)
        lines = []
        zh = bool(CJK_RE.match(word[0]))
        if d.db is None:
            self.dict_phon.set_text("")
            lines.append("<i>Dictionary not installed — see README (Dictionary).</i>")
        elif zh:
            rows = d.db.execute("SELECT simp, trad, pinyin, en FROM zh WHERE simp=? OR trad=?", (word, word)).fetchall()
            self.dict_phon.set_text("  ".join(dict.fromkeys(r[2] for r in rows)) if rows else "")
            for simp, trad, py, en in rows[:6]:
                t = f" ({esc(trad)})" if trad != simp else ""
                lines.append(f"<b>{esc(py)}</b>{t}  {esc(en)}")
            if not rows:
                lines.append("<i>Not in the dictionary.</i>")
        else:
            e = d.lookup_en(word)
            if e is None:
                self.dict_phon.set_text("")
                lines.append("<i>Not in the dictionary.</i>")
            else:
                base = e.get("lemma") or e
                ph = norm_ipa(e["phonetic"] or base["phonetic"])
                self.dict_phon.set_text(f"/{ph}/" if ph else "")
                if e.get("lemma"):
                    lines.append(f"<span alpha='70%'>→ {esc(base['word'])}</span>")
                tr = (base["translation"] or e["translation"] or "").strip()
                tl = [ln.strip() for ln in tr.splitlines() if ln.strip()]
                lines += [esc(ln) for ln in tl[:5]]
                df = [ln.strip() for ln in (base["definition"] or "").splitlines() if ln.strip()][:2]
                if df:
                    lines.append("<span alpha='65%' size='small'>" + esc("\n".join(df)) + "</span>")
                forms = e["forms"] or (base.get("forms") if isinstance(base, dict) else None) or []
                if forms:
                    lines.append("<span alpha='65%'>" + esc(" · ".join(forms)) + "</span>")
        self.dict_body.set_markup("\n".join(lines))
        self.dict_say.set_visible(not zh and bool(shutil.which("spd-say")))
        self.dict_panel.set_reveal_child(True)
        if sentence and self.app.cfg.get("dict_context", True) and d.db is not None:
            self._dict_context(word, sentence, zh)
        if os.environ.get("LINGO_TEST"):
            print(f"lingo: dict {word!r} phon={self.dict_phon.get_text()!r} body={self.dict_body.get_text()[:120]!r}",
                  flush=True)

    def _dict_context(self, word, sentence, zh):
        """One short line: what the word means in THIS sentence (local model)."""
        token = object()
        self._dict_token = token
        self.dict_ctx_spin.set_visible(True)
        self.dict_ctx_spin.set_spinning(True)
        if zh:
            sys_p = ("Give the English meaning of the Chinese word as used in the sentence: part of speech and "
                     "1-4 English words. Output only that, one line.")
        else:
            sys_p = ("Give the Chinese meaning of the English word as used in the sentence: part of speech "
                     "abbreviation (n./v./adj./adv./prep.) and a short Chinese gloss (≤ 12 字). Output only that, "
                     "one line.")
        user = f"Word: {word}\nSentence: {sentence[:400]}"

        def work():
            try:
                self.app.server.ensure(lambda m: None)
                out, _ = self.app.server.complete(sys_p, user, lambda: self._dict_token is not token, 40)
                out = out.strip().splitlines()[0] if out.strip() else ""
            except Exception as e:  # noqa: BLE001
                out = f"[{e}]"

            def show():
                if self._dict_token is token:
                    self.dict_ctx_spin.set_visible(False)
                    if out:
                        self.dict_ctx.set_markup(f"<b>In this sentence:</b> {GLib.markup_escape_text(out)}")
                        self.dict_ctx.set_visible(True)
                        if os.environ.get("LINGO_TEST"):
                            print(f"lingo: dict context {out!r}", flush=True)
                return False

            GLib.idle_add(show)
            self.app.touch()

        threading.Thread(target=work, daemon=True).start()

    def _speak(self):
        w = self.dict_word.get_text()
        if w:
            try:
                subprocess.Popen(["spd-say", "-l", "en", "-w", "--", w], stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
            except FileNotFoundError:
                pass

    # --------------------------------------------------------------- selection
    def grab_selection(self):
        prim = self.get_display().get_primary_clipboard()

        def done(cb, res):
            try:
                text = cb.read_text_finish(res)
            except GLib.Error:
                text = None
            if not text:
                text = self._wl_paste()
            self.set_source(text or "")

        prim.read_text_async(None, done)

    def _wl_paste(self):
        try:
            return subprocess.run(["wl-paste", "--primary", "--no-newline"], capture_output=True,
                                  text=True, timeout=1.5).stdout
        except Exception:
            return ""

    def set_source(self, text):
        text = text.strip()
        if len(text) > self.app.cfg["max_chars"]:
            text = text[: self.app.cfg["max_chars"]]
            self.toast(f"Selection truncated to {self.app.cfg['max_chars']} characters")
        self.gen += 1
        if self._live_id:
            GLib.source_remove(self._live_id)
            self._live_id = 0
        self._last_text = None
        self._live_ready = False
        self.src.set_editable(True)
        self.src.set_cursor_visible(True)
        self._set_src_text(text)
        self._update_left_head()
        if text and self.app.cfg["auto_run"]:
            self.run()
        else:
            self.src.grab_focus()
            self.status.set_text("Type or paste English or 中文 on the left" if not text else "▶ to run")

    # --------------------------------------------------------------- inference
    def _status(self, gen, msg):
        if os.environ.get("LINGO_TEST"):
            print(f"lingo: [{time.strftime('%H:%M:%S')}] status: {msg}", flush=True)
        GLib.idle_add(lambda: (self.gen == gen and self.status.set_text(msg), False)[1])

    def run(self):
        """▶ / new selection / settings change: update everything now (cached parts are reused)."""
        self.refresh(live=False)

    # --------------------------------------------------------------- live engine
    def _prompt_key(self, kind, style):
        c = self.app.cfg
        return (kind, style, c.get("correct_level") if kind == "fix" else "", c.get("writer"), c.get("field"),
                c.get("glossary"))

    def schedule_live(self, delay=None, typing=True):
        """Called after every edit: update ~0.7 s after typing stops (only what changed)."""
        cfg = self.app.cfg
        if typing:
            self._last_edit = time.monotonic()
        if self._live_id:
            GLib.source_remove(self._live_id)
            self._live_id = 0
        if not cfg.get("live", True):
            self.status.set_text("Edited · ▶ to update")
            return
        self._live_id = GLib.timeout_add(int(delay or cfg.get("live_delay_ms", 700)), self._live_fire)

    def _live_fire(self):
        self._live_id = 0
        self.refresh(live=True)
        return False

    def _plan_chunks(self, text, limit):
        chunks, off = [], 0
        for ci, c in enumerate(split_chunks(text, limit)):
            t = c["text"]
            segs_src = segment_chunk(t) if t.strip() else []
            chunks.append({"ci": ci, "off": off, "text": t, "sep": c["sep"], "segs_src": segs_src,
                           "sents": [(s, e) for kd, s, e in segs_src if kd == "sent"], "t": None})
            off += len(t) + len(c["sep"])
        return chunks

    def refresh(self, live=False):
        cfg = self.app.cfg
        text = self.src_text()
        if self._gram_id:
            GLib.source_remove(self._gram_id)
            self._gram_id = 0
        if self._live_id:
            GLib.source_remove(self._live_id)
            self._live_id = 0
        if not text.strip():
            self.gen += 1
            self._clear_sugs()
            self.card_main.set_text("")
            self._last_text = None
            self._busy.clear()
            self._update_left_head()
            return
        same_text = text == self._last_text
        if not same_text:
            self.gen += 1      # cancels requests for the old text (translation and grammar)
        self.fgen += 1
        gen, fgen = self.gen, self.fgen
        self._last_text = text
        forced = MODES[self.mode_dd.get_selected()][0]
        mode = detect_mode(text) if forced == "auto" else forced
        if mode == "en" and not cfg["correct"] and forced == "auto":
            mode = "en2zh" if cfg["meaning"] else "en"
        if mode != self.mode or not self._live_ready:
            self.mode = mode
            self._reset_right(mode)
            self._rprev = {}
            self._live_ready = True
        if self.grammar_sw.get_active() != bool(cfg["correct"]):
            self.grammar_sw.set_active(bool(cfg["correct"]))
        style = STYLES[self.style_dd.get_selected()]
        limit = int(cfg["chunk_chars"])
        tkind = "en" if mode == "zh" else ("zh" if mode == "en2zh" or (mode == "en" and cfg["meaning"]) else None)
        do_fix = mode == "en" and cfg["correct"]
        self.units = align_units(text, limit)
        chunks = self._plan_chunks(text, limit)

        # translation: reuse cached sentences; only changed sentences (or whole changed paragraphs) go out
        tjobs, tsys, tpk = [], None, None
        if tkind and not (same_text and self.rkind == tkind and self.rchunks and "t" in self._busy):
            tsys = meaning_prompt(cfg) if tkind == "zh" else to_en_prompt(style, cfg)
            tpk = self._prompt_key(tkind, style)
            for ch in chunks:
                if not ch["text"].strip():
                    continue
                sents = [ch["text"][s:e] for s, e in ch["sents"]]
                parts = [self.tcache.get((tpk, s)) for s in sents]
                if sents and all(p is not None for p in parts):
                    ch["t"] = ("done", parts)
                elif (tpk, ch["text"]) in self.ccache:
                    ch["t"] = ("raw", self.ccache[(tpk, ch["text"])])
                else:
                    miss = [i for i, p in enumerate(parts) if p is None]
                    if 1 < len(sents) and len(miss) < len(sents) and len(miss) <= max(1, len(sents) // 3):
                        ch["t"] = ("partial", parts)
                        tjobs.append(("partial", ch, miss))
                    else:  # new paragraph or the idea changed a lot: translate the paragraph as a whole
                        ch["t"] = ("pending", self._rprev.get(ch["ci"]))
                        tjobs.append(("full", ch, None))
            self.rchunks, self.rkind, self._tpk = chunks, tkind, tpk
            self._render_right()
        elif not tkind:
            self.rchunks, self.rkind = [], None

        # grammar: underlines from cache now; check new sentences (not the one being typed)
        fjobs, fsys, fpk = [], None, None
        self._clear_sugs()
        if do_fix:
            fsys = fix_prompt(style, cfg)
            fpk = self._prompt_key("fix", style)
            cur = self.src_buf.get_iter_at_mark(self.src_buf.get_insert()).get_offset()
            typing = live and (time.monotonic() - self._last_edit) < cfg.get("grammar_idle_ms", 1800) / 1000
            deferred = False
            for ch in chunks:
                todo = []
                for si, (s, e) in enumerate(ch["sents"]):
                    sent = ch["text"][s:e]
                    base = ch["off"] + s
                    if (fpk, sent) in self.fcache:
                        self._sugs_for_sentence(base, sent, fpk)
                    elif typing and base <= cur <= base + len(sent) + 1:
                        deferred = True   # still being written: check it when typing pauses longer
                    else:
                        todo.append(si)
                if todo:
                    fjobs.append((ch, todo))
            if deferred:
                wait = cfg.get("grammar_idle_ms", 1800) - int((time.monotonic() - self._last_edit) * 1000)
                self._gram_id = GLib.timeout_add(max(200, wait), self._gram_fire)
        self._update_left_head()

        if not tjobs and not fjobs:
            if not self._busy:
                self._finish(gen, 0, 0.0)
            return
        if tjobs:
            self._busy.add("t")
            self.card_main.busy(True)
        if fjobs:
            self._busy.add("f")
            self.left_spinner.set_visible(True)
            self.left_spinner.set_spinning(True)
            self._update_left_head()
        self.app.touch()
        n0 = getattr(self.app.server, "n_req", 0)
        what = []
        if tjobs:
            ns = sum(len(m) if k == "partial" else len(c["sents"]) for k, c, m in tjobs)
            what.append(f"{ns} sentence{'s' if ns != 1 else ''} to translate")
        if fjobs:
            nf = sum(len(t) for _c, t in fjobs)
            what.append(f"{nf} to check")
        self._status(gen, "Working · " + " · ".join(what))
        threading.Thread(target=self._live_worker,
                         args=(gen, fgen, tjobs, tsys, tpk, tkind, fjobs, fsys, fpk, n0), daemon=True).start()

    def _gram_fire(self):
        self._gram_id = 0
        self.refresh(live=True)
        return False

    def _render_right(self):
        """Rebuild the right pane from the per-chunk states (cheap; called on every update)."""
        self._rrender_id = 0
        chunks, kind = self.rchunks, self.rkind
        if not kind:
            return False
        joiner = " " if kind == "en" else ""
        todo = [c for c in chunks if c["text"].strip()]
        parts, k = [], 0
        for ch in chunks:
            if not ch["text"].strip():
                continue
            k += 1
            st = ch["t"] or ("pending", None)
            if st[0] in ("done", "partial"):
                parts += build_segs(ch["text"], ch["segs_src"], st[1], joiner, ch["ci"])
            elif st[0] == "raw":
                parts.append((st[1], (ch["ci"], -1), None))
            elif st[0] == "stream":
                parts.append((st[1] or "…", None, "pending"))
            else:
                parts.append((st[1] or "…", None, "pending"))
            sep = ch["sep"]
            sep = "\n\n" if "\n\n" in sep else ("\n" if "\n" in sep else (" " if kind == "en" and sep else ""))
            if sep and k < len(todo):
                parts.append((sep, None, None))
        self._align_key = None
        self.card_main.render(parts)
        return False

    def _render_right_soon(self):
        if not self._rrender_id:
            self._rrender_id = GLib.timeout_add(120, self._render_right)

    def _live_worker(self, gen, fgen, tjobs, tsys, tpk, tkind, fjobs, fsys, fpk, n0):
        app = self.app
        try:
            app.server.ensure(lambda m: self._status(gen, m))
        except Exception as e:  # noqa: BLE001
            self._status(gen, f"Error: {e}")
            GLib.idle_add(lambda: (self._busy.clear(), self._all_idle(), False)[2])
            return
        t0 = time.time()
        rates = {}
        th = []
        if tjobs:
            th.append(threading.Thread(target=self._translate_jobs, args=(gen, tjobs, tsys, tpk, tkind, rates),
                                       daemon=True))
        if fjobs:
            th.append(threading.Thread(target=self._fix_jobs, args=(gen, fgen, fjobs, fsys, fpk, rates),
                                       daemon=True))
        for t in th:
            t.start()
        for t in th:
            t.join()
        nreq = getattr(app.server, "n_req", 0) - n0
        kinds = ({"t"} if tjobs else set()) | ({"f"} if fjobs else set())
        GLib.idle_add(self._finish, gen, nreq, time.time() - t0, rates.get("t") or rates.get("f"), kinds)
        app.touch()

    def _translate_jobs(self, gen, tjobs, tsys, tpk, tkind, rates):
        srv = self.app.server
        cancelled = lambda: self.gen != gen  # noqa: E731
        joiner = " " if tkind == "en" else ""
        try:
            queue = list(tjobs)
            while queue:
                kind, ch, miss = queue.pop(0)
                if cancelled():
                    return
                text = ch["text"]
                sents = [text[s:e] for s, e in ch["sents"]]
                if kind == "partial":
                    sub = [sents[i] for i in miss]
                    if len(sub) == 1:
                        prompt, user = tsys + context_rule(text), sub[0]
                    else:
                        prompt = numbered_prompt(tsys + context_rule(text), len(sub))
                        user = "\n".join(f"{n}. {s}" for n, s in enumerate(sub, 1))
                    out, rates["t"] = srv.complete(prompt, user, cancelled, est_tokens(" ".join(sub)) * 3 + 64)
                    if cancelled():
                        return
                    got = [clean_model_text(out, sub[0])] if len(sub) == 1 else parse_numbered(out.strip(), len(sub))
                    if not got or not all(g.strip() for g in got):
                        queue.insert(0, ("full", ch, None))  # could not map: redo the paragraph
                        continue
                    parts = list(ch["t"][1])
                    for i, g in zip(miss, got):
                        self.tcache[(tpk, sents[i])] = g.strip()
                        parts[i] = g.strip()
                    ch["t"] = ("done", parts)
                else:
                    multi = 1 < len(sents) <= 60
                    if multi:
                        prompt = numbered_prompt(tsys, len(sents))
                        user = "\n".join(f"{n}. {s}" for n, s in enumerate(sents, 1))
                    else:
                        prompt, user = tsys, (sents[0] if sents else text)
                    buf = []
                    prev = ch["t"][1] if ch["t"] and ch["t"][0] == "pending" else None

                    def tok(p, buf=buf, ch=ch):
                        buf.append(p)
                        shown = re.sub(r"(?m)^\s*\d+[.)]\s*", "", "".join(buf)) if multi else "".join(buf)
                        ch["t"] = ("stream", shown if len(shown) > 12 or not prev else prev)
                        GLib.idle_add(lambda: (self.gen == gen and self._render_right_soon(), False)[1])

                    rates["t"] = srv.stream(prompt, user, tok, cancelled, est_tokens(text) * 3 + 64 * len(sents))
                    if cancelled():
                        return
                    raw = "".join(buf).strip()
                    parts = parse_numbered(raw, len(sents)) if multi else (
                        [clean_model_text(raw, sents[0])] if len(sents) == 1 else None)
                    if parts:
                        for s, p in zip(sents, parts):
                            self.tcache[(tpk, s)] = p.strip()
                        ch["t"] = ("done", [p.strip() for p in parts])
                    else:  # the model merged / split sentences: keep its lines, link the whole paragraph
                        raw = re.sub(r"(?m)^\s*\d+[.)、:：]\s*", "", raw) if multi else raw
                        nl = "\n" if "\n" in text else joiner
                        raw = clean_model_text(nl.join(ln.strip() for ln in raw.splitlines() if ln.strip()), text)
                        self.ccache[(tpk, text)] = raw
                        ch["t"] = ("raw", raw)

                def show(ch=ch):
                    if self.gen != gen:
                        return False
                    st = ch["t"]
                    if st[0] == "done":
                        self._rprev[ch["ci"]] = " ".join(st[1]) if joiner else "".join(st[1])
                    elif st[0] == "raw":
                        self._rprev[ch["ci"]] = st[1]
                    self._render_right()
                    return False
                GLib.idle_add(show)
        except Exception as e:  # noqa: BLE001
            self._status(gen, f"Error: {e}")

    def _fix_jobs(self, gen, fgen, fjobs, fsys, fpk, rates):
        srv = self.app.server
        cancelled = lambda: self.gen != gen or self.fgen != fgen  # noqa: E731
        try:
            for ch, todo in fjobs:
                if cancelled():
                    return
                sents = [ch["text"][ch["sents"][i][0]:ch["sents"][i][1]] for i in todo]
                if len(sents) == 1:
                    out, rates["f"] = srv.complete(fsys, sents[0], cancelled, est_tokens(sents[0]) * 2 + 64)
                    got = [clean_model_text(out, sents[0])]
                else:
                    user = "\n".join(f"{n}. {s}" for n, s in enumerate(sents, 1))
                    out, rates["f"] = srv.complete(numbered_fix_prompt(fsys, len(sents)), user, cancelled,
                                                   est_tokens(user) * 2 + 32 * len(sents))
                    got = parse_numbered(out.strip(), len(sents))
                    if got is None:  # numbering lost: check the sentences one by one
                        got = []
                        for s in sents:
                            if cancelled():
                                return
                            o, rates["f"] = srv.complete(fsys, s, cancelled, est_tokens(s) * 2 + 64)
                            got.append(clean_model_text(o, s))
                if cancelled():
                    return
                for s, g in zip(sents, got):
                    g = (g or "").strip()
                    ratio = len(g) / max(len(s), 1)
                    self.fcache[(fpk, s)] = g if g and 0.45 < ratio < 1.8 else s  # off the rails: no change

                def show(ch=ch, todo=todo):
                    if self.gen != gen or self.fgen != fgen:
                        return False
                    now = self.src_text()
                    for i in todo:
                        s, e = ch["sents"][i]
                        sent, base = ch["text"][s:e], ch["off"] + s
                        if now[base:base + len(sent)] == sent:
                            self._sugs_for_sentence(base, sent, fpk)
                    self._update_left_head()
                    return False
                GLib.idle_add(show)
        except Exception as e:  # noqa: BLE001
            self._status(gen, f"Error: {e}")

    def _finish(self, gen, nreq, secs, rate=None, kinds=None):
        if self.gen != gen:
            return False
        if kinds is None:
            self._busy.clear()
        else:
            self._busy -= kinds
        if "t" not in self._busy:
            self.card_main.busy(False)
        if "f" not in self._busy:
            self.left_spinner.set_visible(False)
        self._update_left_head()
        if self._busy:
            return False
        app = self.app
        if nreq:
            msg = f"{app.cfg['model_label']} · {nreq} request{'s' if nreq != 1 else ''} · {secs:.1f} s"
            if rate:
                msg += f" · {rate:.0f} tok/s"
        else:
            msg = f"{app.cfg['model_label']} · up to date (cached)"
        msg += f" · unloads after {app.cfg['sleep_seconds'] // 60} min idle"
        self.status.set_text(msg)
        if os.environ.get("LINGO_TEST"):
            print(f"lingo: finish requests={nreq} secs={secs:.2f} total_req={getattr(app.server, 'n_req', 0)}",
                  flush=True)
        if self.mode == "en" and app.cfg["alternatives"] == "always" and not getattr(self, "_alts_done", None) == gen:
            self._alts_done = gen
            self.run_alts()
        GLib.idle_add(self._test_hooks)
        return False

    def _all_idle(self):
        for c in (self.card_main, self.card_alt):
            c.busy(False)
        self.left_spinner.set_visible(False)
        self._update_left_head()
        return True

    def _job(self, gen, job, text, rates, progress):
        """Rewrite button only (alternative versions)."""
        kind, sys_p, card = job
        srv = self.app.server
        cancelled = lambda: self.gen != gen  # noqa: E731
        try:
            out, rates[kind] = srv.complete(sys_p, text, cancelled, est_tokens(text) * 4 + 200)

            def show():
                if self.gen != gen:
                    return False
                card.busy(False)
                items = parse_versions(out)
                if len(items) >= 2:
                    card.clean_text = "\n".join(en for en, _ in items)
                    card.show_options(items, self.copy)
                else:
                    card.set_text(out.strip())
                self._status(gen, f"{len(items) if len(items) >= 2 else 'Rewrite'} versions · click one to copy")
                if os.environ.get("LINGO_TEST_REWRITE"):
                    print(f"lingo: rewrites parsed={len(items)} raw={out[:160]!r}", flush=True)
                return False

            GLib.idle_add(show)
        except Exception as e:  # noqa: BLE001
            self._status(gen, f"Error: {e}")
            if card is not None:
                GLib.idle_add(lambda m=str(e): (card.set_text(f"[error] {m}"), card.busy(False), False)[2])

    def run_alts(self):
        """Rewrite button: 3 alternative versions (of the corrected English, or of the Chinese input)."""
        if self.mode not in ("en", "zh", "en2zh"):
            return
        text = self.left_text().strip()
        if not text:
            return
        amode = "zh" if self.mode == "zh" else "en"
        gen = self.gen
        c = self.card_alt
        c.set_visible(True)
        c.set_text("")
        c.busy(True)
        c.title.set_text("REWRITES · click one to copy" if amode == "en" else "OTHER PHRASINGS · click one to copy")
        job = ("alts", alts_prompt(STYLES[self.style_dd.get_selected()], amode), c)
        self.app.touch()
        # on request -> show it where the eye is: top of the pane for English, under the translation for Chinese
        rbox = c.get_parent()
        rbox.reorder_child_after(c, None if amode == "en" else self.card_main)
        vp = self.rscroll.get_child()
        if hasattr(vp, "scroll_to"):
            GLib.idle_add(lambda: (vp.scroll_to(c, None), False)[1])
        self._status(gen, "Rewriting…")

        def work():
            try:
                self.app.server.ensure(lambda m: self._status(gen, m))
            except Exception as e:  # noqa: BLE001
                self._status(gen, f"Error: {e}")
                return
            self._job(gen, job, text, {}, {})
            self.app.touch()

        threading.Thread(target=work, daemon=True).start()

    def _live_test_stage(self):
        """Scripted user actions for tests; True while waiting for the update they trigger."""
        env = os.environ
        st = getattr(self, "_t_stage", 0)
        if env.get("LINGO_TEST_SUGS") or st == 0:
            print("lingo: sugs:", [(q["a"], q["b"]) for q in self.sugs], flush=True)
        if st == 0 and env.get("LINGO_TEST_HOVER") and self.sugs:
            self._t_stage = st = 1
            self._show_pop(self.sugs[0])
            path = env["LINGO_TEST_HOVER"]

            def snap_pop():
                print(f"lingo: hover card visible={self.sug_pop.get_visible()} "
                      f"old={self.sug_old.get_text()!r} new={self.sug_new_lab.get_text()!r} "
                      f"focus_in_text={self.src.has_focus()}", flush=True)
                save_snapshot(self.sug_pop, path)
                save_snapshot(self, path.replace(".png", "_win.png"))
                return False
            GLib.timeout_add(700, snap_pop)
        if st in (0, 1) and env.get("LINGO_TEST_EDIT"):
            old, new = env["LINGO_TEST_EDIT"].split("=>", 1)
            txt = self.src_text()
            i = txt.find(old)
            if i >= 0:
                self._t_stage = 2
                self._t_req0 = getattr(self.app.server, "n_req", 0)
                b = self.src_buf
                print(f"lingo: test edit {old!r} -> {new!r} at {i}", flush=True)
                b.delete_interactive(b.get_iter_at_offset(i), b.get_iter_at_offset(i + len(old)), True)
                b.insert_interactive(b.get_iter_at_offset(i), new, -1, True)
                b.place_cursor(b.get_end_iter())  # cursor away from the edit, like moving on
                self._last_edit = 0  # pretend typing paused long enough for grammar too
                return True
        if st == 2:
            self._t_stage = st = 3
            print(f"lingo: after edit: requests={getattr(self.app.server, 'n_req', 0) - self._t_req0}", flush=True)
            print("lingo: after edit left :", repr(self.src_text()[:200]), flush=True)
        if st in (0, 1, 3) and env.get("LINGO_TEST_ACCEPT") and self.sugs and not getattr(self, "_t_acc", False):
            self._t_acc = True
            self._t_stage = 4
            q = self.sugs[0]
            self._t_req0 = getattr(self.app.server, "n_req", 0)
            print(f"lingo: accept {q['a']!r} -> {q['b']!r}", flush=True)
            self.accept_sug(q)
            return True
        if st == 4:
            self._t_stage = 5
            print(f"lingo: after accept: requests={getattr(self.app.server, 'n_req', 0) - self._t_req0} "
                  f"sugs={len(self.sugs)}", flush=True)
            print("lingo: after accept left:", repr(self.src_text()[:200]), flush=True)
        return False

    # --------------------------------------------------------------- test hooks
    def _test_hooks(self):
        """Env-driven test aids (called after every update). LINGO_SNAPSHOT=/x.png renders the window;
        LINGO_TEST_SUGS=1 prints the suggestions; LINGO_TEST_EDIT="old=>new" edits the text like a user and
        reports what the live update re-sent; LINGO_TEST_ACCEPT=1 accepts the first suggestion;
        LINGO_TEST_HOVER=/x.png opens the hover card of the first suggestion and renders it."""
        if self._live_test_stage():
            return False  # a scripted edit is in progress: wait for the next update
        z = os.environ.get("LINGO_TEST_ZOOM")
        if z:
            for _ in range(abs(int(z))):
                self.app.zoom(1 if int(z) > 0 else -1)
            print(f"lingo: zoom -> {self.app.cfg['font_size_pt']} pt, label {self.zoom_label.get_label()}", flush=True)
        delay = 500
        pt = os.environ.get("LINGO_TEST_PERSIST")
        if pt == "set" and not getattr(self, "_t_pers", False):
            self._t_pers = True
            self.app.zoom(+1)
            self.style_dd.set_selected(1)  # Email -> saves + re-runs
            return False
        if pt == "show":
            print(f"lingo: persisted style={STYLES[self.style_dd.get_selected()]} "
                  f"mode={MODES[self.mode_dd.get_selected()][0]} font={self.app.cfg['font_size_pt']} "
                  f"grammar={self.grammar_sw.get_active()} size={self.app.cfg['win_w']}x{self.app.cfg['win_h']} "
                  f"accent={self.app.cfg['accent']} tone={self.app.cfg['tone']}", flush=True)
        if os.environ.get("LINGO_TEST_GRAMMAR") and not getattr(self, "_t_gram", False):
            self._t_gram = True
            print("lingo: test: switching grammar OFF", flush=True)
            self.grammar_sw.set_active(False)
            return False
        if getattr(self, "_t_gram", False):
            print(f"lingo: after grammar off: mode={self.mode} sugs={len(self.sugs)} "
                  f"left={self.src_text()[:60]!r} right={self.card_main.clean_text[:40]!r}", flush=True)
        a = os.environ.get("LINGO_TEST_ALIGN")  # hover the n-th left sentence (through real coordinates)
        if os.environ.get("LINGO_TEST_PRINT"):
            print("lingo: RIGHT TEXT >>>\n" + self.card_main.clean_text + "\n<<<", flush=True)
        if a:
            keys = [k for _s, _e, k in self.card_main.ranges]
            print(f"lingo: right ranges {len(keys)} keys={keys[:12]}", flush=True)
            if keys:
                key = keys[min(int(a), len(keys) - 1)]
                s, e = self.units[key]
                x, y = self._xy_of(self.src, self._orig_to_buf(s) + 2)
                self._on_src_motion(None, x, y)
                rb, lb = self.card_main.buf, self.src_buf
                def tagged(buf):
                    t = buf.get_tag_table().lookup("align")
                    it = buf.get_start_iter()
                    out = ""
                    while True:
                        if it.has_tag(t):
                            out += it.get_char()
                        if not it.forward_char():
                            break
                    return out
                print(f"lingo: align key={self._align_key} LEFT={tagged(lb)!r} RIGHT={tagged(rb)!r}", flush=True)
        dw = os.environ.get("LINGO_TEST_DICT")  # double-click this word in the left pane
        if dw:
            view = self.src
            txt = self.src_text()
            i = txt.find(dw)
            if i < 0:
                view, txt = self.card_main.view, self.card_main.clean_text
                i = txt.find(dw)
            if i >= 0:
                x, y = self._xy_of(view, i + 1)
                if view is self.src:
                    before = self.src_text()
                    self._on_src_click(None, 1, x, y)
                    self._on_src_click(None, 2, x, y)
                    print(f"lingo: double-click left text unchanged={before == self.src_text()}", flush=True)
                else:
                    self.lookup_at(view, x, y)
                delay = 4000
        snap = os.environ.get("LINGO_SNAPSHOT")
        if snap:
            print("lingo: snapshot scheduled", flush=True)
            GLib.timeout_add(delay, lambda: (save_snapshot(self, snap), False)[1])
        return False

    def _xy_of(self, view, offset):
        """Widget coordinates of a character (test aid)."""
        it = view.get_buffer().get_iter_at_offset(offset)
        r = view.get_iter_location(it)
        x, y = view.buffer_to_window_coords(Gtk.TextWindowType.WIDGET, r.x + 1, r.y + r.height // 2)
        return x, y


def save_snapshot(win, path, tries=40):
    """Debug/test aid: render a window to a PNG (retries: an occluded window may paint nothing)."""
    paint = Gtk.WidgetPaintable(widget=win)
    w, h = win.get_width(), win.get_height()
    snap = Gtk.Snapshot()
    paint.snapshot(snap, w, h)
    node = snap.to_node()
    if node is None:
        if tries > 0:
            win.present()
            win.queue_draw()
            GLib.timeout_add(400, lambda: (save_snapshot(win, path, tries - 1), False)[1])
            return
        print(f"lingo: snapshot FAILED (empty node) w={w} h={h} visible={win.get_visible()} "
              f"mapped={win.get_mapped()}", flush=True)
        return
    win.get_renderer().render_texture(node, None).save_to_png(path)
    print(f"lingo: snapshot {path}", flush=True)


# --------------------------------------------------------------------------- preferences
class Prefs(Adw.PreferencesDialog):
    def __init__(self, app):
        super().__init__(title="Lingo Preferences", search_enabled=False)
        self.app = app
        cfg = app.cfg
        self.page_list = []

        # -- General
        page = Adw.PreferencesPage(title="General", icon_name="preferences-system-symbolic")
        g = Adw.PreferencesGroup(title="English input")
        g.add(self._switch("Correct grammar", "Underline problems; hover to see the fix", "correct"))
        g.add(self._combo("Correction strength", "From real errors only to native-sounding",
                          "correct_level", CORRECT_LEVELS))
        g.add(self._switch("Live update while typing",
                           "Re-translates / re-checks only the sentences you change", "live"))
        g.add(self._switch("Chinese meaning", "Faithful 中文 translation of what you wrote", "meaning"))
        g.add(self._switch("Dictionary: meaning in this sentence",
                           "Double-click a word: also ask the local model what it means here", "dict_context"))
        page.add(g)
        g = Adw.PreferencesGroup(title="Rewrite")
        g.add(self._combo("Rewrite (3 alternative versions)", "On request = only when you click Rewrite",
                          "alternatives", [("ask", "On request"), ("always", "Always")]))
        page.add(g)
        g = Adw.PreferencesGroup(title="Behaviour")
        g.add(self._combo("Default style", None, "style", [(s, s) for s in STYLES]))
        g.add(self._switch("Run when opened", "Check / translate the selection immediately", "auto_run"))
        g.add(self._switch("Hide after copy", None, "hide_after_copy"))
        er = Adw.EntryRow(title="Protected terms (comma separated, never changed or translated)",
                          text=cfg.get("glossary", ""), show_apply_button=True)
        er.connect("apply", lambda r: self._set("glossary", r.get_text().strip()))
        g.add(er)
        page.add(g)
        g = Adw.PreferencesGroup(title="About you",
                                 description="Used only inside the local prompts, to fit edits and terminology.")
        for key, title in (("writer", "Who writes (e.g. a nuclear physicist who is a non-native English speaker)"),
                           ("field", "Field / terminology (e.g. nuclear physics)")):
            r = Adw.EntryRow(title=title, text=cfg.get(key, ""), show_apply_button=True)
            r.connect("apply", lambda w, key=key: self._set(key, w.get_text().strip() or DEFAULTS[key]))
            g.add(r)
        page.add(g)
        self.add(page)
        self.page_list.append(page)

        # -- Appearance
        page = Adw.PreferencesPage(title="Appearance", icon_name="applications-graphics-symbolic")
        g = Adw.PreferencesGroup(title="Theme")
        schemes = [("system", "System"), ("light", "Light"), ("dark", "Dark")]
        if hasattr(Adw, "ToggleGroup"):  # libadwaita >= 1.7
            row = Adw.ActionRow(title="Appearance")
            tg = Adw.ToggleGroup(valign=Gtk.Align.CENTER)
            for name, label in schemes:
                tg.add(Adw.Toggle(name=name, label=label))
            tg.set_active_name(cfg.get("color_scheme", "system"))
            tg.connect("notify::active-name", lambda t, _p: self._set("color_scheme", t.get_active_name(), theme=True))
            row.add_suffix(tg)
            g.add(row)
        else:
            g.add(self._combo("Appearance", None, "color_scheme", schemes, theme=True))
        g.add(self._swatches("Accent", "accent", ["system"] + list(ACCENTS), "System accent"))
        g.add(self._swatches("Background", "tone", ["default"] + list(TONES), "Adwaita default"))
        page.add(g)
        g = Adw.PreferencesGroup(title="Text and layout")
        sr = Adw.SpinRow.new_with_range(FONT_MIN, FONT_MAX, 0.5)
        sr.set_title("Text size (pt)")
        sr.set_subtitle("Also Ctrl+plus / Ctrl+minus / Ctrl+0, Ctrl+mouse wheel, or the main menu")
        sr.set_value(float(cfg.get("font_size_pt", 11.5)))
        sr.connect("notify::value", lambda r, _p: self._set("font_size_pt", round(r.get_value(), 1), theme=True))
        g.add(sr)
        g.add(self._combo("Layout", "Side by side = input left, results right (always)", "layout",
                          [("side", "Side by side"), ("auto", "Auto (stack when narrow)"), ("stacked", "Stacked")],
                          layout=True))
        page.add(g)
        self.add(page)
        self.page_list.append(page)

        # -- Model
        page = Adw.PreferencesPage(title="Model", icon_name="applications-science-symbolic")
        g = Adw.PreferencesGroup(title="Local model",
                                 description="Runs on this machine only; nothing leaves the computer.")
        models = sorted(glob.glob(os.path.join(MODELS_DIR, "*.gguf")))
        if cfg["model"] not in models:
            models.insert(0, cfg["model"])
        g.add(self._combo("Model file", "Takes effect on the next run (server restarts)", "model",
                          [(m, os.path.basename(m)) for m in models], model=True))
        sr = Adw.SpinRow.new_with_range(1, 60, 1)
        sr.set_title("Unload from GPU after idle (min)")
        sr.set_value(max(1, cfg["sleep_seconds"] // 60))
        sr.connect("notify::value", lambda r, _p: self._set("sleep_seconds", int(r.get_value()) * 60, restart=True))
        g.add(sr)
        sr = Adw.SpinRow.new_with_range(1, 240, 1)
        sr.set_title("Quit Lingo after hidden and idle (min)")
        sr.set_value(max(1, int(cfg["exit_minutes"])))
        sr.connect("notify::value", lambda r, _p: self._set("exit_minutes", int(r.get_value())))
        g.add(sr)
        if hasattr(Adw, "ButtonRow"):  # libadwaita >= 1.6
            stop = Adw.ButtonRow(title="Stop model now (free GPU memory)")
            stop.connect("activated", lambda *_: app.stop_model())
        else:
            stop = Adw.ActionRow(title="Stop model now (free GPU memory)")
            b = Gtk.Button(label="Stop", valign=Gtk.Align.CENTER)
            b.connect("clicked", lambda *_: app.stop_model())
            stop.add_suffix(b)
        g.add(stop)
        page.add(g)
        self.add(page)
        self.page_list.append(page)

    def _set(self, key, value, theme=False, restart=False, layout=False):
        cfg = self.app.cfg
        if cfg.get(key) == value:
            return
        cfg[key] = value
        if key == "model":
            cfg["model_label"] = model_label(value)
            restart = True
        save_config(cfg)
        if theme:
            self.app.apply_theme()
        if restart:
            self.app.server.stop()
        win = self.app.win
        if win is not None:
            if layout:
                win.apply_layout()
            if key == "style":
                win.style_dd.set_selected(STYLES.index(value))
            if key in ("correct", "correct_level", "meaning", "glossary", "writer", "field") and win.src_text().strip():
                win.run()  # caches are keyed by these settings, so only what they affect is redone

    def _switch(self, title, subtitle, key):
        r = Adw.SwitchRow(title=title, active=bool(self.app.cfg.get(key)))
        if subtitle:
            r.set_subtitle(subtitle)
        r.connect("notify::active", lambda w, _p: self._set(key, w.get_active()))
        return r

    def _combo(self, title, subtitle, key, items, layout=False, model=False, theme=False):
        r = Adw.ComboRow(title=title, model=Gtk.StringList.new([lab for _v, lab in items]))
        if subtitle:
            r.set_subtitle(subtitle)
        vals = [v for v, _l in items]
        cur = self.app.cfg.get(key)
        r.set_selected(vals.index(cur) if cur in vals else 0)
        r.connect("notify::selected", lambda w, _p: self._set(key, vals[w.get_selected()], layout=layout,
                                                                theme=theme))
        return r

    def _swatches(self, title, key, names, first_tip):
        row = Adw.ActionRow(title=title)
        box = Gtk.Box(spacing=8, valign=Gtk.Align.CENTER)
        group = None
        for n in names:
            b = Gtk.ToggleButton(tooltip_text=first_tip if n == names[0] else n.capitalize(),
                                 valign=Gtk.Align.CENTER)
            b.add_css_class("swatch")
            b.add_css_class(f"swatch-{n}")
            if group is None:
                group = b
            else:
                b.set_group(group)
            b.set_active(self.app.cfg.get(key) == n)
            b.connect("toggled", lambda w, n=n: w.get_active() and self._set(key, n, theme=True))
            box.append(b)
        row.add_suffix(box)
        return row


# --------------------------------------------------------------------------- app
class LingoApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.HANDLES_COMMAND_LINE)
        self.cfg = load_config()
        self.server = Server(self.cfg)
        self.dict = Dictionary(DICT_PATH)
        self.win = None
        self.last_used = time.time()
        self.theme_provider = None
        self.add_main_option("text", ord("t"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
                             "Use this text instead of the selection", None)
        self.add_main_option("empty", ord("e"), GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open with an empty input box", None)
        self.add_main_option("prefs", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Open the preferences", None)
        self.add_main_option("stop", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
                             "Stop the model server and quit", None)

    def touch(self):
        self.last_used = time.time()

    def do_startup(self):
        Adw.Application.do_startup(self)
        disp = Gdk.Display.get_default()
        base = Gtk.CssProvider()
        base.load_from_string(compat_css(BASE_CSS))
        Gtk.StyleContext.add_provider_for_display(disp, base, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.theme_provider = Gtk.CssProvider()
        Gtk.StyleContext.add_provider_for_display(disp, self.theme_provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1)
        Adw.StyleManager.get_default().connect("notify::dark", lambda *_: self.apply_theme(scheme=False))
        self.apply_theme()
        for name, cb in (("prefs", lambda *_: self.show_prefs()), ("stop-model", lambda *_: self.stop_model()),
                         ("shortcuts", lambda *_: self.show_shortcuts()), ("about", lambda *_: self.show_about())):
            act = Gio.SimpleAction.new(name, None)
            act.connect("activate", cb)
            self.add_action(act)
        self.hold()  # stay resident while hidden; released by the idle watchdog
        GLib.timeout_add_seconds(30, self._watchdog)
        signal.signal(signal.SIGTERM, lambda *_: GLib.idle_add(self._quit))

    def zoom(self, step):
        """step +1/-1 = one size step, 0 = reset. Saved to the config (debounced)."""
        pt = float(self.cfg.get("font_size_pt", 11.5))
        pt = DEFAULTS["font_size_pt"] if step == 0 else min(FONT_MAX, max(FONT_MIN, pt + step))
        self.cfg["font_size_pt"] = round(pt, 1)
        self.apply_theme(scheme=False)
        if getattr(self, "_zoom_save", None):
            GLib.source_remove(self._zoom_save)
        self._zoom_save = GLib.timeout_add(800, lambda: (save_config(self.cfg), setattr(self, "_zoom_save", None),
                                                         False)[2])

    def apply_theme(self, scheme=True):
        sm = Adw.StyleManager.get_default()
        if scheme:
            sm.set_color_scheme({"light": Adw.ColorScheme.FORCE_LIGHT, "dark": Adw.ColorScheme.FORCE_DARK}
                                .get(self.cfg.get("color_scheme"), Adw.ColorScheme.DEFAULT))
        self.theme_provider.load_from_string(theme_css(self.cfg, sm.get_dark()))
        if self.win is not None:
            self.win._retheme_tags()
            pct = round(100 * float(self.cfg["font_size_pt"]) / DEFAULTS["font_size_pt"])
            self.win.zoom_label.set_label(f"{pct}%")

    def show_prefs(self):
        if self.win is None:
            self.win = LingoWindow(self)
            self.win.present()
        p = Prefs(self)
        p.present(self.win)
        snap = os.environ.get("LINGO_TEST_PREFS")
        if snap:  # test aid LINGO_TEST_PREFS=/x.png: snapshot every page (x_General.png, ...)
            pgs = p.page_list

            def shoot(k):
                if k >= len(pgs):
                    return False
                p.set_visible_page(pgs[k])

                def take():
                    save_snapshot(self.win, snap.replace(".png", f"_{pgs[k].get_title()}.png"))
                    GLib.timeout_add(200, shoot, k + 1)
                    return False

                GLib.timeout_add(500, take)
                return False

            GLib.timeout_add(700, shoot, 0)

    def show_shortcuts(self):
        spec = {a: k for a, k in (self.cfg.get("shortcuts") or {}).items() if k and a in SHORTCUT_ACTIONS}
        if spec:
            lines = "\n".join(f"{k}   {SHORTCUT_ACTIONS[a]}" for a, k in spec.items())
        else:
            lines = "No in-app shortcuts are set."
        body = ("Super+T   open Lingo on the current mouse selection (GNOME hotkey)\n\n" + lines + "\n\n"
                "To add one, edit \"shortcuts\" in " + CONFIG_PATH.replace(HOME, "~") + ", e.g.\n"
                "{\"run\": \"<Control>Return\", \"hide\": \"Escape\"}\n"
                "Actions: " + ", ".join(SHORTCUT_ACTIONS) + ".\n\n"
                "Ctrl+wheel changes text size. Hover an underlined word for its fix. "
                "Hover a sentence to see its translation. Double-click a word for the dictionary.")
        d = Adw.AlertDialog(heading="Keyboard shortcuts", body=body)
        d.add_response("ok", "OK")
        d.present(self.win)

    def show_about(self):
        a = Adw.AboutDialog(application_name="Lingo", application_icon="io.github.yuhu_physics.Lingo",
                            version=VERSION, developer_name="yuhu-physics",
                            website="https://github.com/yuhu-physics/lingo",
                            license_type=Gtk.License.MIT_X11,
                            comments="Local English check, Chinese ↔ English translation and dictionary.\n"
                                     "Runs entirely on this computer.\n\n"
                                     "Dictionaries: ECDICT (MIT), CC-CEDICT (CC BY-SA 4.0). "
                                     "Model: Qwen3.5 (Apache-2.0) via llama.cpp (MIT).")
        a.present(self.win)

    def stop_model(self):
        self.server.stop()
        if self.win is not None:
            self.win.toast("Model stopped — GPU memory freed")

    def remember_window(self, win):
        cfg = self.cfg
        w, h = win.get_width(), win.get_height()
        changed = False
        if win.get_visible() and w > 300 and h > 200 and (w, h) != (cfg["win_w"], cfg["win_h"]):
            cfg["win_w"], cfg["win_h"] = w, h
            changed = True
        frac = getattr(win, "_pane_frac", None)
        if frac and abs(frac - cfg["pane_frac"]) > 0.01:
            cfg["pane_frac"] = round(frac, 3)
            changed = True
        if changed:
            save_config(cfg)

    def _watchdog(self):
        idle = time.time() - self.last_used
        hidden = self.win is None or not self.win.get_visible()
        if hidden and idle > self.cfg["exit_minutes"] * 60:
            self._quit()
            return False
        return True

    def _quit(self):
        if self.win is not None:
            self.remember_window(self.win)
        self.server.stop()
        self.quit()
        return False

    def do_command_line(self, cmdline):
        opts = cmdline.get_options_dict().end().unpack()
        if opts.get("stop"):
            self._quit()
            return 0
        if self.win is None:
            self.win = LingoWindow(self)
            self.apply_theme(scheme=False)  # sync tag colours + zoom label
        self.win.present()
        self.touch()
        if opts.get("prefs"):
            self.show_prefs()
        elif "text" in opts:
            self.win.set_source(opts["text"])
        elif opts.get("empty"):
            self.win.set_source("")
        else:
            # small delay so the window gets focus first (Wayland only lets focused clients read selections)
            GLib.timeout_add(120, lambda: (self.win.grab_selection(), False)[1])
        return 0

    def do_shutdown(self):
        self.server.stop()
        Adw.Application.do_shutdown(self)


def main():
    if "--check-gui" in sys.argv:  # used by install.sh: are the GUI libraries recent enough?
        v = (Adw.get_major_version(), Adw.get_minor_version())
        print(f"        libadwaita {v[0]}.{v[1]}, GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}")
        return 0 if v >= (1, 5) else 1
    if "--version" in sys.argv:
        print(f"lingo {VERSION}")
        return 0
    if os.environ.get("LINGO_TEST"):  # test aid: `kill -USR1 <pid>` dumps all thread stacks
        import faulthandler
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    app = LingoApp()
    return app.run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
