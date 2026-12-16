"""
The places table: every place a series can belong to, with one stable key, names and aliases,
an administrative parent, and group memberships (WHO and UN regions, EU/EEA, HHS regions).

Keys match core/catalog.py canonical_place_key, so hub data, briefings and the globe join on them:
US states by FIPS ("25"), countries by ISO alpha-2 ("FR"), "GB-ENG", "CA-ON", "CA:atlantic",
"CD-NK". Groups are places too ("WHO:EUR", "EU/EEA", "HHS:1", "UN:western-europe"), so a series
for the EU/EEA aggregate and a question about Europe resolve the same way as one about France.

Sources name places in their own schemes; `PlaceIndex.resolve(scheme, code)` maps them, and an
unknown code returns None so the caller holds the rows and counts them instead of guessing.
Places a hub adds at run time (MetroCast areas, health zones) join through `with_extra`.

First-level subdivisions everywhere else (Bavaria, Catalonia, Lombardy, Guangdong, ~4,500 places)
come from _admin1.tsv, generated from Natural Earth and keyed by ISO 3166-2. Where Natural Earth's
units are below the real first level (French departments, Italian provinces, English local
authorities) the first level is there too, with the units under it. Finer places for a new source
are added by its adapter (as the DRC health zones are) or in this module.
"""

from __future__ import annotations

import csv
import re
import unicodedata
from dataclasses import dataclass, field, replace
from functools import lru_cache
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import polars as pl

from viz.core.geo import (
    CANADA_REF,
    DRC_REF,
    EUROPE_REF,
    HHS_REGIONS,
    ONTARIO_OH_REF,
    US_ABBR_TO_FIPS,
    US_STATES_REF,
)
from viz.core.indicators._countries import COUNTRIES

LEVELS = ("world", "region", "country", "subnational1", "subnational2", "local")

WHO_REGIONS = {
    "AFR": "WHO African Region",
    "AMR": "WHO Region of the Americas",
    "SEAR": "WHO South-East Asia Region",
    "EUR": "WHO European Region",
    "EMR": "WHO Eastern Mediterranean Region",
    "WPR": "WHO Western Pacific Region",
}
EU_EEA = (
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR", "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL",
    "PL", "PT", "RO", "SK", "SI", "ES", "SE", "IS", "LI", "NO",
)
# ISO territories that the US hubs key by FIPS; the ISO code becomes an alias of the FIPS place.
_US_TERRITORY_ISO = {"PR": "72", "GU": "66", "AS": "60", "MP": "69", "VI": "78"}
# Codes sources use that are not ISO 3166-1 (or are reassigned): Eurostat, WHO and ECDC conventions.
# WHO FluNet reports the UK nations as XE/XI/XS/XW and Kosovo as XK.
_ISO2_FIXES = {"UK": "GB", "EL": "GR", "EU": "EU/EEA", "EEA": "EU/EEA",
               "XE": "GB-ENG", "XI": "GB-NIR", "XS": "GB-SCT", "XW": "GB-WLS"}


@dataclass(frozen=True)
class Place:
    key: str
    name: str
    level: str
    parent: Optional[str] = None
    groups: Tuple[str, ...] = ()
    aliases: Tuple[str, ...] = ()
    iso2: Optional[str] = None
    iso3: Optional[str] = None
    population: Optional[float] = None
    population_year: Optional[int] = None
    population_source: str = ""  # census | ibge | eurostat | worldbank | wikidata | a source id ("" = bundled table)
    lat: Optional[float] = None
    lon: Optional[float] = None
    origin: str = "reference"  # reference | hub:<id> | source:<id>
    rank: int = 0  # among reference places, 1 = bundled worldwide subdivisions, which lose name ties to built-in places
    codes: Tuple[Tuple[str, str], ...] = field(default=())  # (scheme, code) pairs that resolve here


def norm_text(s: str) -> str:
    """Casefolded, accent-free, punctuation collapsed to single spaces: the form every name lookup uses."""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def _slug(s: str) -> str:
    return norm_text(s).replace(" ", "-")


def _reference_places() -> List[Place]:
    out: Dict[str, Place] = {}

    def put(p: Place) -> None:
        if p.key in out:
            old = out[p.key]
            p = replace(
                old,
                aliases=tuple(dict.fromkeys(old.aliases + p.aliases)),
                groups=tuple(dict.fromkeys(old.groups + p.groups)),
                codes=tuple(dict.fromkeys(old.codes + p.codes)),
                population=old.population or p.population,
                lat=old.lat if old.lat is not None else p.lat,
                lon=old.lon if old.lon is not None else p.lon,
                parent=old.parent or p.parent,
            )
        out[p.key] = p

    put(Place("WORLD", "World", "world", aliases=("global", "worldwide", "world"), codes=(("who_region", "GLOBAL"),)))
    for code, name in WHO_REGIONS.items():
        put(Place(f"WHO:{code}", name, "region", parent="WORLD", aliases=(f"who {code.lower()}", name.replace("WHO ", "")),
                  codes=(("who_region", code),)))
    put(Place("EU/EEA", "EU/EEA", "region", parent="WORLD", groups=("UN:europe",),
              aliases=("eu", "eea", "european union", "eu eea", "european economic area"), codes=(("iso2", "EU"),)))

    # UN M49 regions, sub-regions and intermediate regions, from the country table
    for row in COUNTRIES:
        reg, sub, mid = row[6], row[7], row[8]
        if reg:
            put(Place(f"UN:{_slug(reg)}", reg, "region", parent="WORLD", aliases=(reg,)))
        if sub:
            put(Place(f"UN:{_slug(sub)}", sub, "region", parent=f"UN:{_slug(reg)}" if reg else "WORLD", aliases=(sub,)))
        if mid:
            put(Place(f"UN:{_slug(mid)}", mid, "region", parent=f"UN:{_slug(sub)}" if sub else "WORLD", aliases=(mid,)))
    # Nextstrain's "North America" is the continent: M49 Northern America, Central America and the Caribbean.
    put(Place("REGION:north-america", "North America", "region", parent="UN:americas", aliases=("north america",),
              codes=(("nextstrain", "North America"),)))
    put(Place("UN:europe", "Europe", "region", codes=(("nextstrain", "Europe"),)))
    north_america = {"Northern America", "Central America", "Caribbean"}
    # Not in ISO 3166-1, but reported separately by WHO and ECDC.
    put(Place("XK", "Kosovo", "country", groups=("WHO:EUR", "UN:southern-europe"),
              aliases=("Kosovo (in accordance with UN Security Council resolution 1244)", "XK", "XKX"), iso2="XK",
              codes=(("iso2", "XK"), ("iso3", "XKX"))))

    for a2, a3, num, name, official, who, reg, sub, mid in COUNTRIES:
        groups = []
        if who:
            groups.append(f"WHO:{who}")
        if mid:
            groups.append(f"UN:{_slug(mid)}")
        elif sub:
            groups.append(f"UN:{_slug(sub)}")
        elif reg:
            groups.append(f"UN:{_slug(reg)}")
        if sub in north_america or mid in north_america:
            groups.append("REGION:north-america")
        if a2 in EU_EEA:
            groups.append("EU/EEA")
        aliases = tuple(x for x in (official, a2, a3) if x)
        codes = (("iso2", a2), ("iso3", a3), ("iso_numeric", num))
        key = _US_TERRITORY_ISO.get(a2, a2)
        put(Place(key, name, "country" if key == a2 else "subnational1", parent=None if key == a2 else "US",
                  groups=tuple(groups), aliases=aliases, iso2=a2, iso3=a3, codes=codes))

    # United States
    hhs_of: Dict[str, str] = {}
    for n, info in HHS_REGIONS.items():
        key = f"HHS:{n}"
        put(Place(key, info["name"], "region", parent="US",
                  aliases=(f"hhs region {n}", f"region {n}", f"hhs {n}", info.get("short") or ""),
                  codes=(("hhs", f"hhs{n}"), ("hhs", str(n)), ("hhs", f"Region {n}"))))
        for abbr in info.get("states") or ():
            fips = US_ABBR_TO_FIPS.get(abbr)
            if fips:
                hhs_of[fips] = key
    for fips, info in US_STATES_REF.items():
        if fips == "US":
            out["US"] = replace(out["US"], name=info["name"])  # "United States", not Natural Earth's formal name
            put(Place("US", info["name"], "country", groups=("WHO:AMR", "UN:northern-america", "REGION:north-america"),
                      aliases=("usa", "united states of america", "us", "america", "united states"), population=info.get("population"),
                      lat=info.get("lat"), lon=info.get("lon"), codes=(("fips", "US"), ("hhs", "US"), ("iso2", "US"))))
            continue
        abbr = info.get("abbr") or ""
        put(Place(fips, info["name"], "subnational1", parent="US", groups=(hhs_of[fips],) if fips in hhs_of else (),
                  aliases=tuple(x for x in (abbr, f"{info['name']} state", *_US_EXTRA_ALIASES.get(fips, ())) if x),
                  population=info.get("population"),
                  lat=info.get("lat"), lon=info.get("lon"), codes=(("fips", fips), ("usps", abbr))))

    # Europe reference table: populations, coordinates, UK nations
    for code, info in EUROPE_REF.items():
        if code.startswith("GB-"):
            put(Place(code, info["name"], "subnational1", parent="GB", aliases=(info["name"],), population=info.get("population"),
                      lat=info.get("lat"), lon=info.get("lon"), codes=(("iso3166_2", code),)))
        elif code in out:
            put(replace(out[code], population=info.get("population"), lat=info.get("lat"), lon=info.get("lon")))

    # Canada (RVDSS keys) and Ontario Health regions
    for loc, info in CANADA_REF.items():
        if loc == "ca":
            put(replace(out["CA"], population=info.get("population"), lat=info.get("lat"), lon=info.get("lon")))
            continue
        lvl = str(info.get("level") or "")
        if lvl == "region":
            key = f"CA:{loc}"
            put(Place(key, info["name"], "region", parent="CA", aliases=(f"{info['name']} canada",), population=info.get("population"),
                      lat=info.get("lat"), lon=info.get("lon")))
        else:
            key = f"CA-{loc.upper()}"
            put(Place(key, info["name"], "subnational1", parent="CA", aliases=(loc.upper(),), population=info.get("population"),
                      lat=info.get("lat"), lon=info.get("lon"), codes=(("iso3166_2", key), ("ca_postal", loc))))
    for loc, info in ONTARIO_OH_REF.items():
        if loc == "Ontario":
            continue
        put(Place(f"CA-ON:{loc}", f"{info['name']} (Ontario Health)", "subnational2", parent="CA-ON",
                  aliases=(f"ontario health {info['name']}", f"{info['name']} ontario"), population=info.get("population"),
                  lat=info.get("lat"), lon=info.get("lon")))

    # DRC provinces
    for code, info in DRC_REF.items():
        if code == "CD":
            put(replace(out["CD"], population=info.get("population"), lat=info.get("lat"), lon=info.get("lon"),
                        aliases=out["CD"].aliases + ("drc", "dr congo", "congo kinshasa")))
            continue
        put(Place(code, info["name"], "subnational1", parent="CD", aliases=(info["name"].replace(" ", "-"),),
                  population=info.get("population"), lat=info.get("lat"), lon=info.get("lon"), codes=(("iso3166_2", code),)))

    # First-level subdivisions worldwide (and their units, where those sit below the first level)
    for p in _admin1_places():
        put(p)
    for iso, alt in _FR_OVERSEAS.items():  # French overseas departments are countries here (GF, MQ, ...)
        k = iso.split("-")[1]
        if k in out:
            put(replace(out[k], codes=out[k].codes + (("iso3166_2", iso), ("iso3166_2", alt))))

    # Short names people use for countries whose reference name is formal
    nick = {"GB": ("uk", "britain", "great britain"), "KR": ("south korea",), "KP": ("north korea",), "RU": ("russia",),
            "IR": ("iran",), "SY": ("syria",), "VN": ("vietnam",), "LA": ("laos",), "BO": ("bolivia",), "VE": ("venezuela",),
            "TZ": ("tanzania",), "MD": ("moldova",), "CZ": ("czech republic",), "TR": ("turkey", "turkiye"), "CI": ("ivory coast",),
            "CG": ("congo brazzaville", "republic of the congo"), "NL": ("holland",), "AE": ("uae",), "TW": ("taiwan",)}
    for k, extra in nick.items():
        if k in out:
            put(replace(out[k], aliases=out[k].aliases + extra))
    return list(out.values())


_POPULATION_TSV = Path(__file__).with_name("_population.tsv")
_ADMIN1_TSV = Path(__file__).with_name("_admin1.tsv")
# How other publishers (CDC NNDSS among them) name US territories.
_US_EXTRA_ALIASES = {"69": ("Commonwealth of the Northern Mariana Islands", "Commonwealth of Northern Mariana Islands", "CNMI"),
                     "78": ("U.S. Virgin Islands", "US Virgin Islands", "USVI")}
# Three-letter codes WHO uses that are not ISO 3166-1: FluID's UK nations, and Madeira in the dengue table.
_ISO3_FIXES = {"X09": "GB-ENG", "X10": "GB-WLS", "X11": "GB-NIR", "X12": "GB-SCT", "MDR": "PT-30"}
_FR_OVERSEAS = {"FR-GF": "FR-GUF", "FR-GP": "FR-GUA", "FR-MQ": "FR-MTQ", "FR-RE": "FR-LRE", "FR-YT": "FR-MAY"}


def _admin1_places() -> List[Place]:
    out: List[Place] = []
    with open(_ADMIN1_TSV, encoding="utf-8", newline="") as f:
        rows = csv.DictReader((line for line in f if not line.startswith("#")), delimiter="\t", quoting=csv.QUOTE_NONE)
        for r in rows:
            codes = tuple(tuple(c.split(":", 1)) for c in r["codes"].split("|") if c)
            out.append(Place(
                key=r["key"], name=r["name"], level=r["level"], parent=r["parent"] or None,
                aliases=tuple(a for a in r["aliases"].split("|") if a), codes=codes,  # type: ignore[arg-type]
                lat=float(r["lat"]) if r["lat"] else None, lon=float(r["lon"]) if r["lon"] else None, rank=1,
            ))
    return out


class PlaceIndex:
    """Lookup over a set of places: by key, by (scheme, code), and by normalised name."""

    def __init__(self, places: Iterable[Place]):
        self.by_key: Dict[str, Place] = {}
        self._codes: Dict[Tuple[str, str], str] = {}
        self._names: Dict[str, List[str]] = {}
        self._anc: Dict[str, Tuple[str, ...]] = {}
        for p in places:
            self.by_key[p.key] = p
        for p in self.by_key.values():
            self._index(p, copy_buckets=False)

    def _index(self, p: Place, *, copy_buckets: bool) -> None:
        for scheme, code in p.codes:
            self._codes.setdefault((scheme, str(code)), p.key)
        for n in (p.name,) + p.aliases:
            nn = norm_text(n)
            if not nn:
                continue
            bucket = self._names.get(nn)
            if bucket is None:
                self._names[nn] = [p.key]
            elif p.key not in bucket:
                # an index made by with_extra shares its parent's lists: copy one before changing it
                self._names[nn] = bucket + [p.key] if copy_buckets else bucket
                if not copy_buckets:
                    bucket.append(p.key)

    def __contains__(self, key: str) -> bool:
        return key in self.by_key

    def get(self, key: str) -> Optional[Place]:
        return self.by_key.get(key)

    def with_extra(self, extra: Iterable[Place]) -> "PlaceIndex":
        """A new index with places added by hubs or sources; a reference place with the same key wins.
        Only the new places are indexed: the ~5,000 reference places are shared, not rebuilt."""
        new = [p for p in extra if p.key not in self.by_key]
        if not new:
            return self
        ix = PlaceIndex.__new__(PlaceIndex)
        ix.by_key = dict(self.by_key)
        ix._codes = dict(self._codes)
        ix._names = dict(self._names)
        ix._anc = {}
        for p in new:
            if p.key not in ix.by_key:
                ix.by_key[p.key] = p
                ix._index(p, copy_buckets=True)
        return ix

    def ancestors(self, key: str) -> Tuple[str, ...]:
        """Every place that contains `key` (parents and groups, transitively), nearest first, key excluded."""
        hit = self._anc.get(key)
        if hit is None:
            hit = self._anc[key] = self._ancestors(key)
        return hit

    def _ancestors(self, key: str) -> Tuple[str, ...]:
        seen: List[str] = []
        frontier = [key]
        while frontier:
            nxt: List[str] = []
            for k in frontier:
                p = self.by_key.get(k)
                if p is None:
                    continue
                for a in ((p.parent,) if p.parent else ()) + p.groups:
                    if a and a not in seen and a != key:
                        seen.append(a)
                        nxt.append(a)
            frontier = nxt
        return tuple(seen)

    def resolve(self, scheme: str, code: object, *, within: Optional[str] = None) -> Optional[str]:
        """
        Map a source's place code to a place key, or None. Schemes: key, fips, usps, iso2, iso3,
        iso3166_2, hasc, hhs, who_region, nextstrain, ca_postal, iso_numeric, name. `within` limits name lookups to
        places under that key, where names repeat across countries.
        """
        if code is None:
            return None
        c = str(code).strip()
        if not c:
            return None
        if scheme == "key":
            return c if c in self.by_key else None
        if scheme == "fips":
            if c.isdigit() and len(c) == 1:
                c = c.zfill(2)
            return self._codes.get(("fips", c))
        if scheme == "usps":
            return self._codes.get(("usps", c.upper()))
        if scheme == "iso2":
            u = c.upper()
            if u in _ISO2_FIXES:
                return _ISO2_FIXES[u] if _ISO2_FIXES[u] in self.by_key else None
            return self._codes.get(("iso2", u))
        if scheme == "iso3":
            u = c.upper()
            if u in _ISO3_FIXES:
                return _ISO3_FIXES[u] if _ISO3_FIXES[u] in self.by_key else None
            return self._codes.get(("iso3", u))
        if scheme == "iso3166_2":
            u = c.upper()
            return u if u in self.by_key else self._codes.get(("iso3166_2", u))
        if scheme == "hasc":
            return self._codes.get(("hasc", c.upper()))
        if scheme in ("hhs", "who_region", "nextstrain", "ca_postal", "iso_numeric"):
            hit = self._codes.get((scheme, c))
            if hit is None and scheme in ("hhs", "who_region"):
                hit = self._codes.get((scheme, c.lower() if scheme == "hhs" else c.upper()))
            return hit
        if scheme == "name":
            keys = self._names.get(norm_text(c)) or []
            if within:
                keys = [k for k in keys if k == within or within in self.ancestors(k)]
            if len(keys) > 1:
                # Ties go to built-in places, then bundled subdivisions, then places a source added; two
                # equally good matches ("Georgia" the country and the state) stay unresolved.
                def tier(k: str) -> int:
                    p = self.by_key[k]
                    return p.rank if p.origin == "reference" else 9
                best = min(tier(k) for k in keys)
                keys = [k for k in keys if tier(k) == best]
            return keys[0] if len(keys) == 1 else None
        raise ValueError(f"unknown place scheme {scheme!r}")

    def frame(self) -> pl.DataFrame:
        """The table as a DataFrame, with each place's full ancestor set for filtering."""
        cached = getattr(self, "_frame", None)
        if cached is not None:
            return cached
        ps = sorted(self.by_key.values(), key=lambda x: (LEVELS.index(x.level) if x.level in LEVELS else 9, x.key))
        df = pl.DataFrame({
            "place_key": [p.key for p in ps], "name": [p.name for p in ps], "level": [p.level for p in ps],
            "parent": [p.parent for p in ps], "groups": [list(p.groups) for p in ps],
            "ancestors": [list(self.ancestors(p.key)) for p in ps], "aliases": [list(p.aliases) for p in ps],
            "iso2": [p.iso2 for p in ps], "iso3": [p.iso3 for p in ps],
            "population": [float(p.population) if p.population else None for p in ps],
            "population_year": [p.population_year for p in ps], "population_source": [p.population_source or None for p in ps],
            "lat": [p.lat for p in ps], "lon": [p.lon for p in ps], "origin": [p.origin for p in ps],
        }, schema={
            "place_key": pl.Utf8, "name": pl.Utf8, "level": pl.Utf8, "parent": pl.Utf8, "groups": pl.List(pl.Utf8),
            "ancestors": pl.List(pl.Utf8), "aliases": pl.List(pl.Utf8), "iso2": pl.Utf8, "iso3": pl.Utf8,
            "population": pl.Float64, "population_year": pl.Int64, "population_source": pl.Utf8, "lat": pl.Float64,
            "lon": pl.Float64, "origin": pl.Utf8,
        })
        self._frame = df  # places never change after the index is made
        return df


def _apply_population(ix: PlaceIndex) -> None:
    """Fill each reference place's population from _population.tsv: the first row that resolves to it wins.

    Two exceptions: Wikidata only fills gaps (a population built into the reference tables stays), and a
    Eurostat region matched by name loses to Wikidata when the two differ more than twofold, which means the
    name matched a different place (a small municipality sharing a NUTS region's name)."""
    try:
        f = open(_POPULATION_TSV, encoding="utf-8", newline="")
    except FileNotFoundError:
        return
    cands: Dict[str, List[Tuple[str, int, Optional[int]]]] = {}
    with f:
        for r in csv.DictReader((line for line in f if not line.startswith("#")), delimiter="\t", quoting=csv.QUOTE_NONE):
            try:
                key = ix.resolve(r["scheme"], r["code"], within=r["within"] or None)
                pop = int(r["population"])
            except (ValueError, KeyError):
                continue
            if key is not None and pop > 0:
                cands.setdefault(key, []).append((r["source"], pop, int(r["year"]) if r["year"] else None))
    for key, rows in cands.items():
        src, pop, year = rows[0]
        wiki = next((c for c in rows if c[0] == "wikidata"), None)
        if src == "eurostat" and wiki and not 0.5 <= pop / wiki[1] <= 2.0:
            src, pop, year = wiki
        if src == "wikidata" and ix.by_key[key].population:
            continue
        ix.by_key[key] = replace(ix.by_key[key], population=pop, population_year=year, population_source=src)


@lru_cache(maxsize=1)
def reference_index() -> PlaceIndex:
    ix = PlaceIndex(_reference_places())
    _apply_population(ix)  # before anything reads ix.frame()
    return ix


def places_from_frame(df: pl.DataFrame) -> List[Place]:
    """Rebuild Place records from a snapshot's places table (the inverse of PlaceIndex.frame, minus codes)."""
    out = []
    for r in df.iter_rows(named=True):
        out.append(Place(
            key=r["place_key"], name=r["name"], level=r["level"], parent=r["parent"], groups=tuple(r["groups"] or ()),
            aliases=tuple(r["aliases"] or ()), iso2=r["iso2"], iso3=r["iso3"], population=r["population"],
            population_year=r.get("population_year"), population_source=r.get("population_source") or "", lat=r["lat"],
            lon=r["lon"], origin=r["origin"] or "reference",
        ))
    return out


def level_for(raw: str) -> str:
    """Map a hub's location level vocabulary onto LEVELS."""
    lv = (raw or "").lower()
    if lv in ("country", "national", "nation"):
        return "country"
    if lv in ("state", "province", "territory", "nation_part"):
        return "subnational1"
    if lv in ("region", "hhs", "health_region"):
        return "region"
    if lv in ("county", "hsa", "metro", "borough", "health_zone", "subnational", "city", "district"):
        return "subnational2"
    return "local"


def dedupe_keep_order(xs: Sequence[str]) -> Tuple[str, ...]:
    return tuple(dict.fromkeys(x for x in xs if x))
