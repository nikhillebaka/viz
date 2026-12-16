"""
Search records and the in-memory entity index.

Every searchable thing becomes one record with a typed id ("place:25", "pathogen:flu.a.h3n2",
"indicator:lab_positivity", "source:who_flunet", "series:<series key>"), a title, alias phrases,
filter facets, a prior weight, and a deterministic text rendering. The rendering is versioned
(TEXT_VERSION) and hashed, so an embedding job later embeds each record once and re-embeds only
records whose text changed; several embedding models can sit beside the same records.

The index here is lexical: exact, prefix (for the word being typed) and small-typo matches over
titles and aliases, AND across words, ranked by match quality then prior weight. It needs no
dependency, answers in milliseconds at today's scale (thousands of series), and is the candidate
generator a later semantic or learned ranker re-scores.
"""

from __future__ import annotations

import bisect
import hashlib
import math
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import polars as pl

from viz.core.indicators.places import norm_text
from datetime import date

from viz.core.indicators.registry import INDICATOR_BY_ID, PATHOGEN_BY_ID, pathogen_ancestors, strata_label

TEXT_VERSION = 1

RECORD_SCHEMA = {
    "id": pl.Utf8,
    "type": pl.Utf8,
    "title": pl.Utf8,
    "subtitle": pl.Utf8,
    "names": pl.List(pl.Utf8),  # what the record itself is called: exact matches rank it first
    "phrases": pl.List(pl.Utf8),  # everything it can be found by (names, plus its components' names)
    "concept_key": pl.Utf8,  # series: indicator|pathogen|place|strata, shared by the same series from several sources
    "text": pl.Utf8,
    "text_hash": pl.Utf8,
    "text_version": pl.Int64,
    "weight": pl.Float64,
    "place_key": pl.Utf8,
    "place_ancestors": pl.List(pl.Utf8),
    "pathogen_id": pl.Utf8,
    "pathogen_ancestors": pl.List(pl.Utf8),
    "indicator_id": pl.Utf8,
    "source_id": pl.Utf8,
    "series_key": pl.Utf8,
    "last_period": pl.Date,
}


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:20]


def build_records(series: pl.DataFrame, places: pl.DataFrame, registry: dict, today: Optional[date] = None) -> pl.DataFrame:
    """Search records for every place, pathogen, indicator and source, and every series."""
    today = today or date.today()
    pl_by = {r["place_key"]: r for r in places.iter_rows(named=True)}
    src_by = {s["id"]: s for s in registry.get("sources") or []}
    n_place = series.group_by("place_key").len() if series.height else pl.DataFrame(schema={"place_key": pl.Utf8, "len": pl.UInt32})
    cover_place = dict(n_place.iter_rows())
    cover_path: Dict[str, int] = {}
    cover_ind: Dict[str, int] = {}
    cover_src: Dict[str, int] = {}
    cover_anc: Dict[str, int] = {}
    for r in series.select("pathogen_id", "indicator_id", "source_id", "place_key").iter_rows():
        for a in pathogen_ancestors(r[0]):
            cover_path[a] = cover_path.get(a, 0) + 1
        cover_ind[r[1]] = cover_ind.get(r[1], 0) + 1
        cover_src[r[2]] = cover_src.get(r[2], 0) + 1
        p = pl_by.get(r[3])
        for a in (p["ancestors"] if p else []) or []:
            cover_anc[a] = cover_anc.get(a, 0) + 1

    rows: List[dict] = []

    def add(rid, typ, title, subtitle, phrases, text, weight, names=None, **facets):
        rec = {k: None for k in RECORD_SCHEMA}
        rec.update(id=rid, type=typ, title=title, subtitle=subtitle, text=text, text_hash=_hash(text), text_version=TEXT_VERSION,
                   weight=float(weight), place_ancestors=[], pathogen_ancestors=[])
        rec["phrases"] = list(dict.fromkeys(p for p in phrases if p))
        rec["names"] = list(dict.fromkeys(p for p in (names if names is not None else phrases) if p))
        rec.update(facets)
        rows.append(rec)

    def cov_weight(n: int) -> float:
        return min(1.0, math.log1p(n) / math.log1p(500))

    place_w: Dict[str, float] = {}

    for key, p in pl_by.items():
        n = cover_place.get(key, 0) + cover_anc.get(key, 0)
        pop = p.get("population") or 0
        w = 0.6 * cov_weight(n) + 0.4 * (min(1.0, math.log10(pop) / 9.0) if pop > 1 else 0.0)
        place_w[key] = w
        parent = pl_by.get(p.get("parent") or "")
        sub = f"{p['level']}" + (f" in {parent['name']}" if parent else "")
        text = f"Place: {p['name']}. Level: {p['level']}." + (f" Part of: {parent['name']}." if parent else "") + (
            f" Also called: {', '.join(p['aliases'] or [])}." if p["aliases"] else "")
        add(f"place:{key}", "place", p["name"], sub, [p["name"], *(p["aliases"] or [])], text, w,
            place_key=key, place_ancestors=list(p["ancestors"] or []))

    for p in registry.get("pathogens") or []:
        n = cover_path.get(p["id"], 0)
        parent = PATHOGEN_BY_ID.get(p.get("parent") or "")
        text = f"{'Syndrome' if p['kind'] == 'syndrome' else 'Pathogen'}: {p['label']}. {p['description']}" + (
            f" Part of: {parent.label}." if parent else "") + (f" Also called: {', '.join(p['aliases'])}." if p["aliases"] else "")
        add(f"pathogen:{p['id']}", "pathogen", p["label"], p["kind"], [p["label"], *p["aliases"]], text, 0.3 + 0.7 * cov_weight(n),
            pathogen_id=p["id"], pathogen_ancestors=list(pathogen_ancestors(p["id"])))

    for i in registry.get("indicators") or []:
        n = cover_ind.get(i["id"], 0)
        text = f"Indicator: {i['label']} ({i['unit'] or i['measure']}). {i['description']}" + (
            f" Also called: {', '.join(i['aliases'])}." if i["aliases"] else "")
        add(f"indicator:{i['id']}", "indicator", i["label"], i["unit"] or i["measure"], [i["label"], *i["aliases"]], text,
            0.3 + 0.7 * cov_weight(n), indicator_id=i["id"])

    for s in src_by.values():
        n = cover_src.get(s["id"], 0)
        text = f"Source: {s['label']}, published by {s['publisher']}. {s['description']} Coverage: {s.get('geography') or 'unspecified'}."
        add(f"source:{s['id']}", "source", s["label"], s["publisher"], [s["label"], *(s.get("aliases") or [])], text,
            0.2 + 0.6 * cov_weight(n), source_id=s["id"])

    for r in series.iter_rows(named=True):
        ind = INDICATOR_BY_ID.get(r["indicator_id"])
        path = PATHOGEN_BY_ID.get(r["pathogen_id"])
        place = pl_by.get(r["place_key"]) or {}
        src = src_by.get(r["source_id"]) or {}
        ind_l = ind.label if ind else r["indicator_id"]
        path_l = path.label if path else r["pathogen_id"]
        place_l = place.get("name") or r["place_key"]
        strata = r["strata"] or ""
        strata_l = strata_label(strata)
        title = f"{path_l} {_mid_sentence(ind_l)}, {place_l}" + (f" ({strata_l})" if strata_l else "")
        phrases = [title, ind_l, path_l, place_l, *(ind.aliases if ind else ()), *(path.aliases if path else ()),
                   *(place.get("aliases") or []), src.get("label") or r["source_id"], *(src.get("aliases") or []), strata_l]
        # Fresh series outrank ones that stopped reporting; national and well-covered places outrank small ones.
        fresh = 0.0
        if r.get("last_period") is not None:
            age = (today - r["last_period"]).days
            limit = max(21.0, 3.0 * float(r.get("cadence_days") or 7.0))
            fresh = 1.0 if age <= limit else max(0.0, 1.0 - (age - limit) / 365.0)
        text = (f"Series: {ind_l} for {path_l} in {place_l}" + (f", {strata_l}" if strata_l else "") +
                f". Source: {src.get('label') or r['source_id']}. Unit: {ind.unit if ind else ''}." +
                (f" Observations from {r['first_period']} to {r['last_period']}." if r.get("first_period") else ""))
        add(f"series:{r['series_key']}", "series", title, src.get("label") or r["source_id"], phrases, text,
            0.35 * fresh + 0.35 * place_w.get(r["place_key"], 0.0) + 0.3 * cov_weight(int(r.get("n_obs") or 0)),
            names=[title], concept_key="|".join((r["indicator_id"], r["pathogen_id"], r["place_key"], strata)),
            place_key=r["place_key"], place_ancestors=list(place.get("ancestors") or []), pathogen_id=r["pathogen_id"],
            pathogen_ancestors=list(pathogen_ancestors(r["pathogen_id"])), indicator_id=r["indicator_id"],
            source_id=r["source_id"], series_key=r["series_key"], last_period=r.get("last_period"))

    # column lists build far faster than a list of dicts
    return pl.DataFrame({k: [r[k] for r in rows] for k in RECORD_SCHEMA}, schema=RECORD_SCHEMA)


def _within_edits(a: str, b: str, k: int) -> bool:
    """True when Levenshtein(a, b) <= k (k is 1 or 2); bails out early."""
    if abs(len(a) - len(b)) > k:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        best = cur[0]
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            best = min(best, cur[j])
        if best > k:
            return False
        prev = cur
    return prev[-1] <= k


def _mid_sentence(label: str) -> str:
    """"Test positivity" -> "test positivity", but "ICU patients" keeps its acronym."""
    first = label.split(" ", 1)[0]
    return label if len(first) > 1 and first.isupper() else label[:1].lower() + label[1:]


@dataclass
class Hit:
    id: str
    type: str
    title: str
    subtitle: str
    score: float
    series_key: Optional[str] = None
    also: int = 0  # the same series from this many other sources


class EntityIndex:
    """Lexical index over search records. Built once per store version; read-only after."""

    def __init__(self, records: pl.DataFrame):
        self.ids: List[str] = records["id"].to_list() if records.height else []
        self.types: List[str] = records["type"].to_list() if records.height else []
        self.titles: List[str] = records["title"].to_list() if records.height else []
        self.subtitles: List[str] = records["subtitle"].to_list() if records.height else []
        self.weights: List[float] = records["weight"].to_list() if records.height else []
        self.series_keys: List[Optional[str]] = records["series_key"].to_list() if records.height else []
        self.concepts: List[Optional[str]] = records["concept_key"].to_list() if records.height else []
        # how specific a series' pathogen is (flu 0, flu.a 1, ...): on a tie, "flu" means flu before its subtypes
        self.depth: List[int] = [k.split("|")[2].count(".") if k and k.count("|") >= 4 else 0 for k in self.series_keys]
        self.names: List[List[str]] = [
            [n for n in dict.fromkeys(norm_text(x) for x in (names or []) if x) if n]
            for names in (records["names"].to_list() if records.height else [])
        ]
        self.name_words: List[Set[str]] = [{w for n in names for w in n.split()} for names in self.names]
        self.postings: Dict[str, Set[int]] = {}
        # multi-word phrases per record ("valley fever"), so a query naming one whole outranks scattered words
        self.multi: List[Tuple[str, ...]] = []
        self.single: List[Set[str]] = []  # one-word phrases: a query word that is one of these stands on its own
        phrase_lists = records["phrases"].to_list() if records.height else []
        for i, phrases in enumerate(phrase_lists):
            normed = [norm_text(p) for p in (phrases or []) if p]
            normed = [p for p in dict.fromkeys(normed) if p]
            self.multi.append(tuple(p for p in normed if " " in p))
            self.single.append({p for p in normed if " " not in p})
            for p in normed:
                for tok in p.split():
                    self.postings.setdefault(tok, set()).add(i)
        self.vocab: List[str] = sorted(self.postings)
        # multi-word place names ("new england", "west virginia"): a query naming only part of one means another place
        self.place_multi: Set[str] = {n for i, names in enumerate(self.names) if self.types[i] == "place" for n in names if " " in n}

    def __len__(self) -> int:
        return len(self.ids)

    def _match(self, tok: str, prefix: bool) -> Tuple[Dict[int, float], Set[str]]:
        """Records matching one query token with the best strength per record, and the words that matched."""
        out: Dict[int, float] = {}
        words: Set[str] = set()
        if tok in self.postings:
            words.add(tok)
            for i in self.postings[tok]:
                out[i] = 1.0
        if prefix and len(tok) >= 1:
            lo = bisect.bisect_left(self.vocab, tok)
            hi = bisect.bisect_left(self.vocab, tok + "\uffff")
            for v in self.vocab[lo:hi]:
                if v == tok:
                    continue
                words.add(v)
                s = 0.55 + 0.35 * (len(tok) / len(v))
                for i in self.postings[v]:
                    if out.get(i, 0.0) < s:
                        out[i] = s
        if not out and len(tok) >= 4:
            k = 1 if len(tok) < 8 else 2
            lo = bisect.bisect_left(self.vocab, tok[0])
            hi = bisect.bisect_left(self.vocab, tok[0] + "\uffff")
            for v in self.vocab[lo:hi]:
                cands = (v, v[: len(tok)], v[: len(tok) + 1]) if prefix else (v,)
                if any(_within_edits(tok, c, k) for c in cands):
                    words.add(v)
                    for i in self.postings[v]:
                        if out.get(i, 0.0) < 0.45:
                            out[i] = 0.45
        return out, words

    def search(self, query: str, *, limit: int = 20, types: Optional[Sequence[str]] = None) -> List[Hit]:
        q = norm_text(query)
        if not q:
            return []
        toks = q.split()
        typing_last = not query.rstrip("\n").endswith(" ")
        per_tok: List[Dict[int, float]] = []
        matched_words: List[Set[str]] = []
        for n, tok in enumerate(toks):
            last = n == len(toks) - 1
            # Every word may be an abbreviation ("flu hosp ca"); a finished word that is not the last one
            # matches as a prefix only when it is at least 3 letters.
            m, words = self._match(tok, prefix=(last and typing_last) or len(tok) >= 3)
            per_tok.append(m)
            matched_words.append(words)
        scores: Dict[int, float] = dict(per_tok[0])
        for m in per_tok[1:]:
            scores = {i: scores[i] + s for i, s in m.items() if i in scores}
        if not scores and len(toks) > 1:
            # Nothing has every word ("catalonia flu", where there is no such series): return the entities
            # that do match (the place, the pathogen), so the caller can still build a view from them.
            # Series are left out: one that misses a word is about something else (flu in another place).
            lead: Set[int] = set()
            for m in per_tok:
                ok = {i: s for i, s in m.items() if self.types[i] != "series" and s > 0.45}  # no typo guesses
                for i, s in ok.items():
                    scores[i] = scores.get(i, 0.0) + s
                if ok:  # the best entity for each word leads, so "catalonia" yields Catalonia, not more flu
                    lead.add(max(ok, key=lambda i: (ok[i] + 0.25 * self.weights[i], -i)))
            for i in lead:
                scores[i] += 0.5 * len(toks)
        if not scores:
            return []
        allowed = set(types) if types else None
        hits: List[Tuple[float, int]] = []
        for i, s in scores.items():
            if allowed and self.types[i] not in allowed:
                continue
            base = s / len(toks)
            bonus = 0.0
            for p in self.names[i]:
                if p == q:
                    bonus = max(bonus, 0.6)
                elif p.startswith(q):
                    bonus = max(bonus, 0.3)
            if not bonus and all(words & self.name_words[i] for words in matched_words):
                # Every word hit the record's own name (a typo, or words out of order). Reward how much of
                # the name the query covers, so "massachusets" finds the state before its series.
                hit_words = set().union(*matched_words)
                cover = max((sum(w in hit_words for w in n.split()) / len(n.split()) for n in self.names[i] if n), default=0.0)
                bonus = 0.4 * cover
            if len(toks) > 1:
                # the query contains one of the record's multi-word phrases whole: "valley fever arizona" means
                # coccidioidomycosis (alias "valley fever"), not Rift Valley fever, which only shares the words
                padded = f" {q} "
                whole = max((len(p.split()) for p in self.multi[i] if f" {p} " in padded), default=0)
                bonus += 0.5 * whole / len(toks)
                # ...and the reverse: "england" matched only inside "new england" means another place than the one asked for
                qset = set(toks)
                if any(p in self.place_multi and f" {p} " not in padded and any(w in qset and w not in self.single[i] for w in p.split())
                       for p in self.multi[i]):
                    bonus -= 1.0 / len(toks)  # about what a missed word would cost
            hits.append((base + bonus + 0.25 * self.weights[i], i))
        hits.sort(key=lambda x: (-round(x[0], 9), self.depth[x[1]], self.titles[x[1]]))
        # One hit per series concept: the best-ranked source stands for the others.
        out: List[Hit] = []
        seen: Dict[str, Hit] = {}
        for sc, i in hits:
            c = self.concepts[i]
            if c and c in seen:
                seen[c].also += 1
                continue
            h = Hit(self.ids[i], self.types[i], self.titles[i], self.subtitles[i], round(sc, 4), self.series_keys[i])
            if c:
                seen[c] = h
            if len(out) < limit:
                out.append(h)
        return out


def facets_filter(records: pl.DataFrame, *, place: Optional[str] = None, pathogen: Optional[str] = None,
                  indicator: Optional[str] = None, source: Optional[str] = None) -> pl.DataFrame:
    """Records under a place and a pathogen (ancestors included), for one indicator or source."""
    f = records
    if place:
        f = f.filter((pl.col("place_key") == place) | pl.col("place_ancestors").list.contains(place))
    if pathogen:
        f = f.filter(pl.col("pathogen_ancestors").list.contains(pathogen))
    if indicator:
        f = f.filter(pl.col("indicator_id") == indicator)
    if source:
        f = f.filter(pl.col("source_id") == source)
    return f


def hits_json(hits: Iterable[Hit]) -> List[dict]:
    return [{"id": h.id, "type": h.type, "title": h.title, "subtitle": h.subtitle, "score": h.score,
             **({"series_key": h.series_key} if h.series_key else {}), **({"also": h.also} if h.also else {})} for h in hits]
