#!/usr/bin/env python3
"""Turn a field test's logs into a list of things to fix.

Reads what field-test mode wrote (inmoov/fieldlog.py): logs/fieldtest/*.jsonl
by default, or any .jsonl files / directories / downloaded bundle .zip given.
Prints a Markdown report:

  overview        turns, bare wakes, operator flags and notes
  speed           seconds to first word, by route; silent waits; awkward fillers
  fillers         what played, and questions the rules sorted wrong
  hearing         where the two speech engines disagreed
  misses          didn't-catch, errors, refusals, cloud fallbacks
  interruptions   talked over / walked away / superseded, and what he was saying
  operator flags  every 👎 with its note, heard text and reply
  repeat askers   the questions asked most — candidates for instant answers
  cost            tokens and dollars by model
  health          temperature, WiFi, internet and Pi drop-outs
  fix list        the above, boiled down

    python3 tools/fieldtest_report.py                       # all of logs/fieldtest
    python3 tools/fieldtest_report.py --date 2026-12-09
    python3 tools/fieldtest_report.py fred-fieldtest-20261209-1630.zip > report.md
"""
from __future__ import annotations

import argparse
import collections
import json
import re
import statistics
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# $ per million tokens: (input, output). Cache reads 0.1x input, writes 1.25x.
PRICES = {"claude-haiku-4-5": (1.00, 5.00), "claude-haiku-5": (0.10, 0.50),
          "claude-sonnet-5": (3.00, 15.00), "claude-opus-5": (5.00, 25.00)}
WEB_SEARCH_PER = 10.0 / 1000

SILENT_WAIT = 2.0        # seconds to first sound with no filler: too long
AWKWARD_GAP = 0.35       # filler started this close before the answer was ready


def load(paths: list[str], date: str | None) -> list[dict]:
    rows: list[dict] = []

    def take(text: str, name: str):
        if date and date not in name:
            return
        for line in text.splitlines():
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    pass

    if not paths:
        paths = [str(ROOT / "logs" / "fieldtest")]
    for p in map(Path, paths):
        if p.is_dir():
            for f in sorted(p.glob("*.jsonl")):
                take(f.read_text(encoding="utf-8", errors="replace"), f.name)
        elif p.suffix == ".zip":
            with zipfile.ZipFile(p) as z:
                for n in sorted(z.namelist()):
                    if n.startswith("fieldtest/") and n.endswith(".jsonl"):
                        take(z.read(n).decode("utf-8", "replace"), n)
        elif p.exists():
            take(p.read_text(encoding="utf-8", errors="replace"), p.name)
    rows.sort(key=lambda r: r.get("t", ""))
    return rows


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    return v[min(len(v) - 1, int(round(q * (len(v) - 1))))]


def fmt(x, unit="s") -> str:
    return "—" if x is None else f"{x:.2f}{unit}"


def price(model: str) -> tuple[float, float] | None:
    for fam, p in PRICES.items():
        if (model or "").startswith(fam):
            return p
    return None


def norm(q: str) -> str:
    q = re.sub(r"[^a-z0-9' ]", " ", (q or "").lower())
    q = re.sub(r"^(hey |hi |ok |okay )?(fred|freddie|alfred)\b", " ", q)
    return " ".join(q.split())


def report(rows: list[dict]) -> str:
    from inmoov import fillers                      # the rules being judged

    out: list[str] = []
    w = out.append
    turns = [r for r in rows if r.get("kind") == "turn"]
    flags = [r for r in rows if r.get("kind") == "flag"]
    notes = [r for r in rows if r.get("kind") == "note"]
    health = [r for r in rows if r.get("kind") == "health"]
    events = [r for r in rows if r.get("kind") == "event"]
    by_id = {t.get("id"): t for t in turns}
    fixes: list[str] = []

    w("# FRED field test report\n")
    if not rows:
        w("No field-test rows found. Was field-test mode on?\n")
        return "\n".join(out)
    w(f"{rows[0].get('t', '?')} → {rows[-1].get('t', '?')}\n")

    # ---- overview ----------------------------------------------------------
    voice = [t for t in turns if t.get("source") == "voice"]
    bare = sum(1 for e in events if e.get("what") == "bare_wake")
    good = sum(1 for f in flags if f.get("verdict") == "good")
    bad = [f for f in flags if f.get("verdict") == "bad"]
    w("## Overview\n")
    w(f"- Turns: **{len(turns)}** ({len(voice)} by voice, {len(turns) - len(voice)} typed)")
    w(f"- Bare \"Fred\" wakes (answered \"Yes?\"): {bare}")
    w(f"- Operator flags: 👍 {good} · 👎 {len(bad)} · notes {len(notes)}")
    routes = collections.Counter(t.get("route", "?") for t in turns)
    w("- Routes: " + ", ".join(f"{k} {v}" for k, v in routes.most_common()))
    hours = collections.Counter(t.get("t", "")[11:13] for t in turns)
    w("- By hour: " + ", ".join(f"{h}:00 {n}" for h, n in sorted(hours.items())) + "\n")

    # ---- speed -------------------------------------------------------------
    w("## Speed (seconds from his hearing the question)\n")
    w("| route | turns | first word p50 | p90 | max |")
    w("|---|---|---|---|---|")
    for route in sorted(routes):
        fa = [t["at"]["first_audio"] for t in turns
              if t.get("route") == route and "first_audio" in t.get("at", {})]
        w(f"| {route} | {routes[route]} | {fmt(pct(fa, .5))} | {fmt(pct(fa, .9))} | "
          f"{fmt(max(fa) if fa else None)} |")
    asr = [t["hearing"]["asr_s"] for t in voice if (t.get("hearing") or {}).get("asr_s")]
    if asr:
        w(f"\nTranscription (before the clock above starts): p50 {fmt(pct(asr, .5))}, "
          f"p90 {fmt(pct(asr, .9))}.")
    silent = [t for t in turns if "first_audio" in t.get("at", {})
              and not t.get("fillers") and t["at"]["first_audio"] > SILENT_WAIT]
    w(f"\n**Silent waits** (no filler, first word after {SILENT_WAIT:.0f} s): {len(silent)}")
    for t in silent[:10]:
        w(f"- {t['at']['first_audio']:.1f}s · {t.get('route')} · “{t.get('heard')}”")
    if silent:
        fixes.append(f"{len(silent)} turns waited >{SILENT_WAIT:.0f} s in silence — "
                     "lower fillers.CHAT_DELAY or teach the rules these questions.")
    awkward = []
    for t in turns:
        at, fl = t.get("at", {}), t.get("fillers") or []
        if fl and "filler" in at and "first_sentence" in at \
                and at["first_sentence"] - at["filler"] < AWKWARD_GAP \
                and fl[0].get("kind") != "chat":
            awkward.append(t)
    w(f"\n**Awkward fillers** (a long filler when the answer was already there): {len(awkward)}")
    for t in awkward[:10]:
        w(f"- “{t['fillers'][0]['line']}” before “{t.get('heard')}” "
          f"(answer ready {t['at']['first_sentence'] - t['at']['filler']:+.2f}s after)")
    if awkward:
        fixes.append(f"{len(awkward)} fillers played on top of a ready answer — "
                     "those questions belong in 'chat' (see list above).")
    w("")

    # ---- fillers -----------------------------------------------------------
    w("## Fillers\n")
    played = collections.Counter(f.get("kind") for t in turns for f in t.get("fillers") or [])
    asked = collections.Counter((t.get("kinds") or ["—"])[0] for t in turns if t.get("kinds"))
    w("| kind | questions | filler played |")
    w("|---|---|---|")
    for k in sorted(set(asked) | set(played)):
        w(f"| {k} | {asked.get(k, 0)} | {played.get(k, 0)} |")
    wrong = [t for t in turns if (t.get("kinds") or [None])[0] == "chat"
             and (t.get("brain") or {}).get("tool_waits")]
    if wrong:
        w(f"\nSorted as chat, but the model then searched or looked ({len(wrong)}) — "
          "add these to the fillers.py rules:")
        for t in wrong[:15]:
            w(f"- “{t.get('heard')}” → {', '.join(t['brain']['tool_waits'])} "
              f"(rules today: {fillers.classify(t.get('heard', ''))})")
        fixes.append(f"{len(wrong)} questions the filler rules called chat turned into "
                     "searches/looks — extend the rules.")
    dropped = [d for t in turns for d in t.get("dropped") or []]
    if dropped:
        w(f"\nModel announcements dropped as duplicates: {len(dropped)} "
          f"(e.g. “{dropped[0]}”)")
    w("")

    # ---- hearing -----------------------------------------------------------
    w("## Hearing\n")
    paths = collections.Counter((t.get("hearing") or {}).get("path", "—") for t in voice)
    w("- Path: " + ", ".join(f"{k} {v}" for k, v in paths.most_common()))
    diff = [t for t in voice if (h := t.get("hearing") or {}).get("refined")
            and norm(h["refined"]) != norm(h.get("vosk", ""))]
    w(f"- The second engine changed the words in {len(diff)} of {len(voice)} voice turns")
    for t in diff[:15]:
        h = t["hearing"]
        w(f"  - vosk “{h.get('vosk')}” → “{h.get('refined')}”")
    w("")

    # ---- misses ------------------------------------------------------------
    w("## Misses\n")
    caught = [t for t in turns if (t.get("reply") or "").startswith("Sorry, I didn't catch")]
    errors = [t for t in turns if t.get("error") or t.get("route") == "error"]
    refused = [t for t in turns if t.get("refused")]
    fell = [t for t in turns if (t.get("brain") or {}).get("fell_back")]
    w(f"- “Didn't catch that”: {len(caught)}")
    w(f"- Errors: {len(errors)}")
    w(f"- Refusals: {len(refused)}")
    w(f"- Fell back to the local model (cloud failed): {len(fell)}")
    for label, group in (("error", errors), ("refused", refused), ("didn't catch", caught)):
        for t in group[:8]:
            w(f"  - {label}: “{t.get('heard')}” {('— ' + str(t.get('error'))[:80]) if t.get('error') else ''}")
    if errors or fell:
        fixes.append(f"{len(errors)} errors and {len(fell)} cloud fallbacks — check the "
                     "health section for WiFi/internet drops at those times.")
    if refused:
        fixes.append(f"{len(refused)} refusals — read them; a children's-event question "
                     "being declined is worth a prompt tweak.")
    w("")

    # ---- interruptions -----------------------------------------------------
    w("## Interruptions\n")
    cut = [t for t in turns if t.get("interrupted")]
    reasons = collections.Counter(t["interrupted"] for t in cut)
    w("- " + (", ".join(f"{k} {v}" for k, v in reasons.most_common()) or "none"))
    for t in cut[:12]:
        at = t.get("at", {})
        w(f"  - {t['interrupted']} at {at.get('interrupted', 0):.1f}s · "
          f"“{t.get('heard')}” → “{(t.get('reply') or '')[:80]}”")
    walked = reasons.get("walked_away", 0)
    long_ = [t for t in turns if t.get("words", 0) > 30]
    if walked:
        fixes.append(f"{walked} visitors walked away mid-answer — answers average "
                     f"{statistics.mean([t.get('words', 0) for t in turns] or [0]):.0f} words; "
                     f"{len(long_)} ran over 30.")
    w("")

    # ---- operator flags ----------------------------------------------------
    w("## Operator flags (👎)\n")
    if not bad:
        w("None.\n")
    for f in bad:
        t = by_id.get(f.get("turn")) or {}
        w(f"- {f.get('t', '')[11:16]} “{t.get('heard') or f.get('heard')}” → "
          f"“{(t.get('reply') or '')[:100]}”" + (f" — **{f['note']}**" if f.get("note") else ""))
    if bad:
        fixes.append(f"{len(bad)} answers flagged 👎 by the operator — the list above, "
                     "in their words.")
    w("")

    # ---- notes -------------------------------------------------------------
    if notes:
        w("## Field notes\n")
        for n in notes:
            w(f"- {n.get('t', '')[11:16]} {n.get('text')}")
        w("")

    # ---- repeat questions --------------------------------------------------
    w("## Most-asked (candidates for instant, offline answers)\n")
    counts = collections.Counter(norm(t.get("heard", "")) for t in turns
                                 if t.get("route") not in ("matched",))
    for q, n in counts.most_common(15):
        if n >= 2:
            w(f"- {n}× “{q}”")
    w("")

    # ---- cost --------------------------------------------------------------
    w("## Cost\n")
    total = 0.0
    by_model: dict[str, list] = collections.defaultdict(lambda: [0, 0, 0.0, 0])
    for t in turns:
        b = t.get("brain") or {}
        m = b.get("model")
        if not m or b.get("backend") != "claude":
            continue
        p = price(m)
        inp, outp = b.get("input_tokens", 0), b.get("output_tokens", 0)
        cr, cw = b.get("cache_read_input_tokens", 0), b.get("cache_creation_input_tokens", 0)
        usd = 0.0
        if p:
            usd = (inp * p[0] + cr * p[0] * 0.1 + cw * p[0] * 1.25 + outp * p[1]) / 1e6
        usd += b.get("web_searches", 0) * WEB_SEARCH_PER
        row = by_model[m]
        row[0] += 1; row[1] += inp + cr + cw; row[2] += usd; row[3] += outp
        total += usd
    if by_model:
        w("| model | turns | input tok | output tok | $ |")
        w("|---|---|---|---|---|")
        for m, (n, i, usd, o) in by_model.items():
            w(f"| {m} | {n} | {i:,} | {o:,} | {usd:.3f} |")
    w(f"\nTotal ≈ **${total:.2f}**\n")

    # ---- health ------------------------------------------------------------
    w("## Health\n")
    if not health:
        w("No samples.\n")
    else:
        temps = [h["soc_c"] for h in health if isinstance(h.get("soc_c"), (int, float))]
        w(f"- Samples: {len(health)}; chip max {fmt(max(temps) if temps else None, ' °C')}")
        for key, label in (("internet", "Internet"), ("head_pi", "Head Pi"),
                           ("chest_pi", "Chest Pi")):
            down = [h for h in health if h.get(key) is False]
            if down:
                w(f"- {label} unreachable in {len(down)} samples "
                  f"(first {down[0].get('t', '')[11:16]}, last {down[-1].get('t', '')[11:16]})")
                if key == "internet":
                    fixes.append(f"Internet was down in {len(down)} health samples — "
                                 "the cloud brain was unavailable then.")
        dbm = [v["dbm"] for h in health for v in (h.get("wifi") or {}).values()
               if isinstance(v, dict) and "dbm" in v]
        if dbm:
            w(f"- WiFi signal: worst {min(dbm):.0f} dBm, median {statistics.median(dbm):.0f} dBm")
        mem = [h["mem_used_pct"] for h in health if h.get("mem_used_pct") is not None]
        if mem:
            w(f"- Memory used: max {max(mem):.0f}%")
        if temps and max(temps) > 90:
            fixes.append(f"The chip reached {max(temps):.0f} °C — check airflow in the torso.")
    w("")

    # ---- fix list ----------------------------------------------------------
    w("## Fix list\n")
    if not fixes:
        w("Nothing stood out. 🎉")
    for i, f in enumerate(fixes, 1):
        w(f"{i}. {f}")
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("paths", nargs="*", help="jsonl files, directories or bundle .zip")
    ap.add_argument("--date", help="only files whose name contains this (2026-12-09)")
    ap.add_argument("--out", help="write the report here instead of stdout")
    a = ap.parse_args()
    text = report(load(a.paths, a.date))
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
        print(f"wrote {a.out}")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
