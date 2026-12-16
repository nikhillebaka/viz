#!/usr/bin/env python3
"""
Regenerate the indicator store's bundled place tables from their public sources.

  core/indicators/_countries.py   every ISO 3166-1 country: codes, display name, WHO region, UN M49 regions
  core/indicators/_admin1.tsv     first-level subdivisions worldwide (states, provinces, regions), keyed by ISO 3166-2
  core/indicators/_population.tsv latest population of countries and subdivisions, by the codes sources use

Sources:
  - ISO 3166-1 codes and UN M49 regions: github.com/datasets/country-codes (data/country-codes.csv)
  - WHO region membership: WHO GHO API, COUNTRY dimension
  - Country display names: next/geo/world-countries-50m.json (Natural Earth 1:50m, already in the repo)
  - Subdivisions: Natural Earth 10m admin-1 states/provinces attribute table (public domain)
  - Population, most authoritative first (the first row that resolves to a place wins):
      US states: US Census Bureau population estimates (public domain)
      Brazilian states: IBGE population estimates, SIDRA table 6579 (open data, attribution)
      EU/EFTA NUTS regions: Eurostat demo_r_pjanaggr3 (CC BY 4.0), matched to places by name within the country
      Countries: World Bank WDI SP.POP.TOTL (CC BY 4.0)
      Everything else with an ISO 3166 code: Wikidata population statements (CC0)

Run it when a source changes (a new country code, a Natural Earth release), then review the diff and run
the tests: the tables are data, so every change to them is a change to how places resolve. Corrections and
finer places for a particular source belong in core/indicators/places.py, which this never touches.

Usage:
    ./.venv/bin/python rebuild_places.py                    # download sources, rewrite both tables
    ./.venv/bin/python rebuild_places.py --only admin1      # just the subdivisions (reads _countries.py)
    ./.venv/bin/python rebuild_places.py --only population  # just the population table
    ./.venv/bin/python rebuild_places.py --cache DIR        # keep downloads in DIR and reuse them
    ./.venv/bin/python rebuild_places.py --out DIR          # write the tables to DIR instead, to compare

Standard library only. Downloads are parsed as CSV, JSON and dBase data, never executed.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import struct
import sys
import tempfile
import unicodedata
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent
OUT_DIR = ROOT / "core" / "indicators"
NE_TOPO = ROOT / "next" / "geo" / "world-countries-50m.json"

NE_RAW = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master"


def _wikidata(prop: str) -> str:
    """Wikidata query URL: every non-deprecated population statement of items with an ISO code property."""
    return "https://query.wikidata.org/sparql?" + urllib.parse.urlencode({"query": (
        f"SELECT ?code ?pop ?time ?rank WHERE {{ ?item wdt:{prop} ?code . ?item p:P1082 ?st . "
        "?st ps:P1082 ?pop ; wikibase:rank ?rank . FILTER(?rank != wikibase:DeprecatedRank) OPTIONAL { ?st pq:P585 ?time } }")})
SOURCES = {
    "country-codes.csv": "https://raw.githubusercontent.com/datasets/country-codes/main/data/country-codes.csv",
    "gho-country.json": "https://ghoapi.azureedge.net/api/DIMENSION/COUNTRY/DimensionValues",
    "ne_10m_admin_1_states_provinces.dbf": f"{NE_RAW}/10m_cultural/ne_10m_admin_1_states_provinces.dbf",
    "ne-VERSION": f"{NE_RAW}/VERSION",
    "worldbank-pop.json": "https://api.worldbank.org/v2/country/all/indicator/SP.POP.TOTL?format=json&per_page=20000&date=2015:2030",
    "census-states.csv": "https://www2.census.gov/programs-surveys/popest/datasets/2020-2025/state/totals/NST-EST2025-ALLDATA.csv",
    "ibge-uf.json": "https://apisidra.ibge.gov.br/values/t/6579/n3/all/v/all/p/last%201",
    "eurostat-nuts.json": ("https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data/demo_r_pjanaggr3"
                           "?format=JSON&sex=T&age=TOTAL&unit=NR&lastTimePeriod=1"),
    # one query per code property: the two together time out on the query service
    "wikidata-iso3166_2.csv": _wikidata("P300"),
    "wikidata-iso2.csv": _wikidata("P297"),
}


def fetch(name: str, cache: Path) -> Path:
    path = cache / name
    if path.is_file() and path.stat().st_size > 0:
        return path
    print(f"downloading {SOURCES[name]}", file=sys.stderr)
    headers = {"User-Agent": "viz-rebuild-places/1.0 (open-source data visualization)"}
    if name.startswith("wikidata"):
        headers["Accept"] = "text/csv"
    req = urllib.request.Request(SOURCES[name], headers=headers)
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = resp.read()
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


def norm(s: str) -> str:
    """Same normalisation as places.norm_text: casefolded, accent-free, punctuation to single spaces."""
    s = unicodedata.normalize("NFKD", str(s))
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def slug(s: str) -> str:
    return norm(s).replace(" ", "-")


# ------------------------------------------------------------------------------------------ countries


def build_countries(cc_csv: Path, gho_json: Path, ne_topo: Path, out: Path) -> List[tuple]:
    with open(cc_csv, encoding="utf-8", newline="") as f:
        cc = list(csv.DictReader(f))
    gho = {x["Code"]: x.get("ParentCode") for x in json.loads(gho_json.read_text(encoding="utf-8"))["value"]}
    topo = json.loads(ne_topo.read_text(encoding="utf-8"))
    ne: Dict[str, str] = {}
    for g in list(topo["objects"].values())[0]["geometries"]:
        if g.get("id") and (g.get("properties") or {}).get("name"):
            ne[str(g["id"]).zfill(3)] = g["properties"]["name"]
    rows = []
    for r in cc:
        a2, a3 = r.get("ISO3166-1-Alpha-2") or "", r.get("ISO3166-1-Alpha-3") or ""
        num = (r.get("ISO3166-1-numeric") or "").zfill(3)
        if not a2 or not a3:
            continue
        official = (r.get("official_name_en") or "").strip()
        ne_name = ne.get(num) or ""
        # Natural Earth's short names, except its abbreviations ("Dem. Rep. Congo"), where the UN name reads better
        name = (official if "." in ne_name and official else ne_name) or official or a3
        rows.append((a2, a3, num, name, official if official and official != name else "", gho.get(a3) or "",
                     (r.get("Region Name") or "").strip(), (r.get("Sub-region Name") or "").strip(),
                     (r.get("Intermediate Region Name") or "").strip()))
    rows.sort()
    with open(out, "w", encoding="utf-8") as f:
        f.write('"""Generated country reference table. Do not edit by hand.\n\n'
                "Columns: ISO 3166-1 alpha-2, alpha-3, numeric; display name (Natural Earth 1:50m, public domain, else the UN M49\n"
                "official name); UN M49 official name when it differs; WHO region (WHO GHO country dimension); UN M49 region,\n"
                "sub-region and intermediate region. Codes and memberships are reference facts; refresh by regenerating, not editing.\n"
                '"""\n\nCOUNTRIES = (\n')
        for row in rows:
            f.write("    " + repr(row) + ",\n")
        f.write(")\n")
    print(f"{out.name}: {len(rows)} countries, {sum(1 for r in rows if r[5])} with a WHO region", file=sys.stderr)
    return rows


# ---------------------------------------------------------------------------------------- subdivisions


def read_dbf(path: Path, encoding: str = "utf-8") -> List[dict]:
    """Minimal dBase III reader: the attribute table of a shapefile."""
    with open(path, "rb") as f:
        n, hlen, rlen = struct.unpack("<xxxxIHH20x", f.read(32))
        fields = []
        while True:
            d = f.read(32)
            if not d or d[0] == 0x0D:
                break
            fields.append((d[:11].split(b"\0")[0].decode("ascii"), chr(d[11]), d[16]))
        f.seek(hlen)
        rows = []
        for _ in range(n):
            rec = f.read(rlen)
            if rec[:1] == b"*":  # deleted record
                continue
            pos, row = 1, {}
            for name, typ, ln in fields:
                v = rec[pos:pos + ln].decode(encoding, "replace").strip("\x00 \t\r\n")
                pos += ln
                if typ in "NF":
                    try:
                        row[name] = float(v) if v else None
                    except ValueError:
                        row[name] = None
                else:
                    row[name] = v
            rows.append(row)
    return rows


# Countries the places table already covers in more detail (geo.py), and US territories keyed by FIPS there.
SKIP = {"US", "CA", "CD"}
US_TERRITORY = {"PR": "72", "GU": "66", "AS": "60", "MP": "69", "VI": "78"}
IT_EN = {"IT-25": "Lombardy", "IT-21": "Piedmont", "IT-52": "Tuscany", "IT-82": "Sicily", "IT-88": "Sardinia", "IT-75": "Apulia",
         "IT-23": "Aosta Valley", "IT-32": "Trentino-South Tyrol", "IT-36": "Friuli Venezia Giulia", "IT-62": "Lazio"}
ES = {  # Natural Earth region name -> (ISO 3166-2 autonomous community, English name)
    "Andalucía": ("ES-AN", "Andalusia"), "Aragón": ("ES-AR", "Aragon"), "Asturias": ("ES-AS", "Asturias"),
    "Canary Is.": ("ES-CN", "Canary Islands"), "Cantabria": ("ES-CB", "Cantabria"), "Castilla y León": ("ES-CL", "Castile and León"),
    "Castilla-La Mancha": ("ES-CM", "Castilla-La Mancha"), "Cataluña": ("ES-CT", "Catalonia"), "Ceuta": ("ES-CE", "Ceuta"),
    "Extremadura": ("ES-EX", "Extremadura"), "Foral de Navarra": ("ES-NC", "Navarre"), "Galicia": ("ES-GA", "Galicia"),
    "Islas Baleares": ("ES-IB", "Balearic Islands"), "La Rioja": ("ES-RI", "La Rioja"), "Madrid": ("ES-MD", "Community of Madrid"),
    "Melilla": ("ES-ML", "Melilla"), "Murcia": ("ES-MC", "Region of Murcia"), "País Vasco": ("ES-PV", "Basque Country"),
    "Valenciana": ("ES-VC", "Valencian Community"),
}
ES_LOCAL = {"ES-CT": ("Catalunya",), "ES-PV": ("Euskadi",), "ES-VC": ("Comunitat Valenciana", "Comunidad Valenciana"),
            "ES-NC": ("Navarra",), "ES-IB": ("Illes Balears",), "ES-MD": ("Comunidad de Madrid",), "ES-MC": ("Región de Murcia",),
            "ES-CN": ("Canarias",), "ES-AN": ("Andalucía",), "ES-CL": ("Castilla y León",)}
LK = {"LK-1": "Western", "LK-2": "Central", "LK-3": "Southern", "LK-4": "Northern", "LK-5": "Eastern", "LK-6": "North Western",
      "LK-7": "North Central", "LK-8": "Uva", "LK-9": "Sabaragamuwa"}
BE = {"Flemish": ("BE-VLG", "Flanders", ("Flemish Region", "Vlaanderen", "Vlaams Gewest")),
      "Walloon": ("BE-WAL", "Wallonia", ("Walloon Region", "Wallonie", "Région wallonne")),
      "Capital Region": ("BE-BRU", "Brussels-Capital Region", ("Brussels", "Bruxelles", "Brussel"))}
GB_NATION = {"England": "GB-ENG", "Scotland": "GB-SCT", "Wales": "GB-WLS", "Northern Ireland": "GB-NIR"}
GB_ENG_REGION = {"Greater London": "London", "East": "East of England"}


def _is_latin(s: str) -> bool:
    return bool(norm(s)) and all(ord(ch) < 0x250 or unicodedata.combining(ch) for ch in unicodedata.normalize("NFKD", s))


def _aliases(r: dict, display: str) -> List[str]:
    names = [r["name"], *r["name_alt"].split("|"), r["woe_name"], *r["name_local"].split("|"),
             r["name_en"], r["name_es"], r["name_fr"], r["name_pt"], r["name_de"], r["name_it"]]
    seen, out = {norm(display)}, []
    for n in names:
        n = (n or "").strip()
        k = norm(n)
        if n and len(k) >= 3 and k not in seen and _is_latin(n):
            seen.add(k)
            out.append(n)
    return out


def _region_of(r: dict) -> Optional[Tuple[str, Optional[str], Optional[str], tuple, str]]:
    """Where Natural Earth's unit sits below the real first level: (key, name, level, aliases, parent) of that level."""
    c, reg, cod = r["iso_a2"], r["region"], r["region_cod"]
    if c == "FR" and cod.startswith("FR-"):
        return cod, reg, "subnational1", (), "FR"
    if c == "IT" and cod.startswith("IT-"):
        en = IT_EN.get(cod)
        return cod, en or reg, "subnational1", ((reg,) if en else ()), "IT"
    if c == "ES" and reg in ES:
        k, en = ES[reg]
        return k, en, "subnational1", (reg, *ES_LOCAL.get(k, ())), "ES"
    if c == "PH" and cod.startswith("PH-"):
        m = re.match(r"^(.*?)\s*\((.*)\)$", reg)
        name, extra = (m.group(1), (m.group(2), reg)) if m else (reg, ())
        return cod, name, "subnational1", extra, "PH"
    if c == "LK" and cod in LK:
        return cod, f"{LK[cod]} Province", "subnational1", (LK[cod], reg), "LK"
    if c == "BE" and reg in BE:
        k, en, extra = BE[reg]
        return k, en, "subnational1", extra, "BE"
    if c == "GB" and r["geonunit"] == "England" and reg:
        name = GB_ENG_REGION.get(reg, reg)
        return f"GB-ENG:{slug(name)}", name, "region", ((reg,) if reg != name else ()) + (f"{name} England",), "GB-ENG"
    if c == "GB":
        return GB_NATION[r["geonunit"]], None, None, (), "GB"  # the nations are built into places.py
    return None


def build_admin1(dbf: Path, ne_version: str, countries: Sequence[str], out: Path) -> int:
    country = set(countries)
    rows = read_dbf(dbf)
    iso_n = Counter(r["iso_3166_2"] for r in rows)
    hasc_n = Counter(r["code_hasc"] for r in rows if r["code_hasc"])
    per_country = Counter(r["iso_a2"] for r in rows)
    places: Dict[str, dict] = {}
    child_count: Counter = Counter()

    def put(key, name, level, parent, lat=None, lon=None, aliases=(), codes=()):
        if key in places:
            p = places[key]
            p["aliases"] = list(dict.fromkeys(p["aliases"] + [a for a in aliases if norm(a) != norm(p["name"])]))
            p["codes"] = list(dict.fromkeys(p["codes"] + list(codes)))
            return
        places[key] = {"key": key, "name": name, "level": level, "parent": parent, "lat": lat, "lon": lon,
                       "aliases": [a for a in dict.fromkeys(aliases) if norm(a) != norm(name)], "codes": list(dict.fromkeys(codes))}

    units, fr_overseas = [], []
    for r in rows:
        c, iso = r["iso_a2"], r["iso_3166_2"]
        if c in SKIP or (c not in country and c not in US_TERRITORY) or per_country[c] < 2:
            continue  # covered elsewhere, not a country here, or a one-unit country (the unit is the country)
        if c == "FR" and r["type_en"].startswith("Overseas"):
            fr_overseas.append(r)  # countries in the places table (GF, MQ, GP, RE, YT)
            continue
        parent = US_TERRITORY.get(c, c)
        pre = iso.split("-", 1)[0]
        if pre != c and pre in country and pre not in SKIP:
            parent = pre  # ISO 3166-2 assigns it to another country than Natural Earth does (Crimea, Sevastopol)
        level = "subnational1"
        reg = _region_of(r)
        if reg:
            rkey, rname, rlevel, raliases, rparent = reg
            if rname:
                put(rkey, rname, rlevel, rparent, aliases=raliases)
            parent, level = rkey, "subnational2"
        child_count[parent] += 1
        units.append((r, parent, level))

    for r, parent, level in units:
        iso = r["iso_3166_2"]
        good_iso = iso_n[iso] == 1 and re.fullmatch(r"[A-Z]{2}-[A-Z0-9]{1,3}", iso or "")
        key = iso if good_iso else f"{r['iso_a2']}:ne-{r['adm1_code'].split('-')[-1]}"  # Natural Earth's own id
        display = r["name_en"] or r["name"]
        if iso == "GB-LND":
            display = "City of London"  # Natural Earth calls it London, the name of the region it sits in
        codes = [("iso3166_2", iso)] if good_iso else []
        if r["code_hasc"] and hasc_n[r["code_hasc"]] == 1:
            codes.append(("hasc", r["code_hasc"]))
        al = _aliases(r, display)
        if parent in places:  # a unit never answers to its parent's name
            al = [a for a in al if norm(a) not in {norm(places[parent]["name"]), *map(norm, places[parent]["aliases"])}]
        if parent in places and child_count[parent] == 1 and places[parent]["level"] != "region":
            # a region with one unit (Madrid, Asturias, Ceuta, Aosta Valley, Brussels): one place, not two
            pp = places[parent]
            put(parent, pp["name"], pp["level"], pp["parent"], aliases=[display, *al], codes=codes)
            if pp["lat"] is None:
                pp["lat"], pp["lon"] = r["latitude"], r["longitude"]
            continue
        if key in places:
            raise SystemExit(f"duplicate subdivision key {key}")
        put(key, display, level, parent, r["latitude"], r["longitude"], al, codes)

    pts = defaultdict(list)  # regions without a point of their own: the mean of their units' label points
    for p in places.values():
        if p["lat"] is not None and p["parent"] in places:
            pts[p["parent"]].append((p["lat"], p["lon"]))
    for k, v in pts.items():
        if places[k]["lat"] is None:
            places[k]["lat"] = round(sum(a for a, _ in v) / len(v), 4)
            places[k]["lon"] = round(sum(b for _, b in v) / len(v), 4)

    def esc(s):
        return str(s).replace("\t", " ").replace("\n", " ").replace("|", "/")

    overseas = sorted({(r["iso_3166_2"], r["region_cod"]) for r in fr_overseas})
    with open(out, "w", encoding="utf-8") as f:
        f.write(f"# First-level subdivisions worldwide. Generated from Natural Earth {ne_version} 10m admin-1 states/provinces\n")
        f.write("# (public domain, https://www.naturalearthdata.com) by rebuild_places.py. Corrections and finer places go in "
                "places.py, so a regeneration keeps them.\n")
        f.write("# Columns: key, name, level, parent, lat, lon, aliases (|), codes (scheme:code |).\n")
        f.write("# French overseas departments are countries in the places table; their ISO 3166-2 codes: "
                + " ".join(f"{a}={b}" for a, b in overseas) + "\n")
        f.write("key\tname\tlevel\tparent\tlat\tlon\taliases\tcodes\n")
        for p in sorted(places.values(), key=lambda p: (p["parent"], p["key"])):
            lat = "" if p["lat"] is None else f"{p['lat']:.4f}"
            lon = "" if p["lon"] is None else f"{p['lon']:.4f}"
            f.write("\t".join([p["key"], esc(p["name"]), p["level"], p["parent"], lat, lon,
                               "|".join(esc(a) for a in p["aliases"]), "|".join(f"{s}:{c}" for s, c in p["codes"])]) + "\n")
    lv = Counter(p["level"] for p in places.values())
    print(f"{out.name}: {len(places)} places {dict(lv)}", file=sys.stderr)
    return len(places)


_IBGE_UF = {"11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO", "21": "MA", "22": "PI", "23": "CE",
            "24": "RN", "25": "PB", "26": "PE", "27": "AL", "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP",
            "41": "PR", "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF"}
_NUTS_COUNTRY = {"EL": "GR", "UK": "GB"}


def build_population(wb: Path, census: Path, ibge: Path, eurostat: Path, wikidata: Dict[str, Path], out: Path) -> int:
    """Rows (scheme, code, within, population, year, source); places.py resolves each and the first row per place wins."""
    rows: List[tuple] = []
    # US states, DC and Puerto Rico
    with census.open(encoding="latin-1", newline="") as f:
        reader = csv.DictReader(f)
        cols = sorted(c for c in (reader.fieldnames or []) if re.fullmatch(r"POPESTIMATE\d{4}", c))
        if not cols:
            raise SystemExit("census table: no POPESTIMATE columns")
        latest = cols[-1]
        for r in reader:
            if r.get("SUMLEV") == "040" and r.get(latest):
                rows.append(("fips", r["STATE"].zfill(2), "", int(r[latest]), int(latest[-4:]), "census"))
    # Brazilian states
    data = json.loads(ibge.read_text(encoding="utf-8"))
    for r in data[1:]:
        uf = _IBGE_UF.get(str(r.get("D1C")))
        v = str(r.get("V") or "")
        if uf and v.isdigit():
            rows.append(("iso3166_2", f"BR-{uf}", "", int(v), int(r["D3N"]), "ibge"))
    # EU and EFTA NUTS 1-3, matched by name within the country (coarsest level first)
    js = json.loads(eurostat.read_text(encoding="utf-8"))
    geo = js["dimension"]["geo"]["category"]
    year = int(next(iter(js["dimension"]["time"]["category"]["index"])))
    idx_to_code = {i: c for c, i in geo["index"].items()}
    nuts = []
    for i, v in js["value"].items():
        code = idx_to_code.get(int(i))
        if not code or not 3 <= len(code) <= 5 or code.endswith("Z") or code.endswith("ZZ"):
            continue
        nuts.append((len(code), code, geo["label"][code], int(v)))
    for _lvl, code, label, v in sorted(nuts):
        cc = _NUTS_COUNTRY.get(code[:2], code[:2])
        rows.append(("name", label, cc, v, year, "eurostat"))
    # countries
    payload = json.loads(wb.read_text(encoding="utf-8"))
    best: Dict[str, Tuple[int, int]] = {}
    for r in payload[1] if len(payload) > 1 else []:
        iso3, val, yr = r.get("countryiso3code") or "", r.get("value"), r.get("date") or ""
        if len(iso3) == 3 and val and yr.isdigit() and (iso3 not in best or int(yr) > best[iso3][1]):
            best[iso3] = (int(val), int(yr))
    rows.extend(("iso3", iso3, "", v, y, "worldbank") for iso3, (v, y) in sorted(best.items()))
    # Wikidata: latest dated statement per code, preferred rank breaking ties
    wd: Dict[tuple, tuple] = {}
    for scheme, path in wikidata.items():
        with path.open(encoding="utf-8", newline="") as f:
            for r in csv.DictReader(f):
                try:
                    pop = int(float(r["pop"]))
                except (TypeError, ValueError):
                    continue
                yr = int(r["time"][:4]) if (r.get("time") or "")[:4].isdigit() else 0
                k = (scheme, r["code"].strip().upper())
                cand = (yr, r["rank"].endswith("PreferredRank"), pop)
                if pop > 0 and (k not in wd or cand > wd[k]):
                    wd[k] = cand
    rows.extend((sch, code, "", pop, yr or None, "wikidata") for (sch, code), (yr, _p, pop) in sorted(wd.items()))
    with out.open("w", encoding="utf-8", newline="") as f:
        f.write("# Latest population by the codes sources use. Generated by rebuild_places.py from: US Census Bureau (public domain),\n"
                "# IBGE (open data), Eurostat (CC BY 4.0), World Bank WDI (CC BY 4.0) and Wikidata (CC0). places.py resolves each row;\n"
                "# the first row that resolves to a place gives its population, so the order is the precedence.\n")
        w = csv.writer(f, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_NONE, escapechar="\\")
        w.writerow(["scheme", "code", "within", "population", "year", "source"])
        for r in rows:
            w.writerow([r[0], r[1].replace("\t", " "), r[2], r[3], r[4] or "", r[5]])
    print(f"{out.name}: {len(rows)} rows ({Counter(r[5] for r in rows)})", file=sys.stderr)
    return len(rows)


def _countries_from_module(path: Path) -> List[str]:
    """The alpha-2 codes in an existing _countries.py, read as data rather than imported."""
    return re.findall(r"^\s+\('([A-Z]{2})',", path.read_text(encoding="utf-8"), flags=re.M)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Regenerate the bundled country and subdivision tables.")
    ap.add_argument("--only", choices=("countries", "admin1", "population"), help="rebuild one table only")
    ap.add_argument("--cache", type=Path, help="directory for downloads; reused when the files are already there")
    ap.add_argument("--out", type=Path, default=OUT_DIR, help=f"where to write the tables (default {OUT_DIR})")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="viz-places-") as tmp:
        cache = args.cache or Path(tmp)
        cache.mkdir(parents=True, exist_ok=True)
        if args.only == "population":
            build_population(fetch("worldbank-pop.json", cache), fetch("census-states.csv", cache), fetch("ibge-uf.json", cache),
                             fetch("eurostat-nuts.json", cache),
                             {"iso3166_2": fetch("wikidata-iso3166_2.csv", cache), "iso2": fetch("wikidata-iso2.csv", cache)},
                             args.out / "_population.tsv")
            return 0
        if args.only in (None, "countries"):
            rows = build_countries(fetch("country-codes.csv", cache), fetch("gho-country.json", cache), NE_TOPO,
                                   args.out / "_countries.py")
            codes = [r[0] for r in rows]
        else:
            codes = _countries_from_module(args.out / "_countries.py")
        if args.only in (None, "admin1"):
            version = fetch("ne-VERSION", cache).read_text(encoding="utf-8").strip()
            build_admin1(fetch("ne_10m_admin_1_states_provinces.dbf", cache), version, codes, args.out / "_admin1.tsv")
        if args.only is None:
            build_population(fetch("worldbank-pop.json", cache), fetch("census-states.csv", cache), fetch("ibge-uf.json", cache),
                             fetch("eurostat-nuts.json", cache),
                             {"iso3166_2": fetch("wikidata-iso3166_2.csv", cache), "iso2": fetch("wikidata-iso2.csv", cache)},
                             args.out / "_population.tsv")
    return 0


if __name__ == "__main__":
    sys.exit(main())
