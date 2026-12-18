"""
Live external epidemiological, wastewater, epidemic-trend, virology, and genomic
clade feed fetcher and Parquet cache store for Place-First Briefings.

Every upstream feed is open and unauthenticated (Socrata CDC Open Data, CMU
Delphi Epidata, WHO RespiMart FluNet, UKHSA Data Dashboard, Nextstrain), making
both on-demand refresh and scheduled background refreshes in a persistent server
straightforward. Cached tables live as atomic Parquet files plus metadata JSON
under `<data_dir>/briefings/`.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import csv
from datetime import date, datetime, timedelta, timezone
import gzip
import html
import io
import json
import logging
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zipfile

import polars as pl

from viz.core.geo import (
    EUROPE_REF,
    HHS_REGIONS,
    STATE_TO_HHS_REGION,
    US_ABBR_TO_FIPS,
    US_NAME_TO_FIPS,
    US_STATES_REF,
)

logger = logging.getLogger("viz.briefing_feeds")

DEFAULT_HTTP_TIMEOUT_SEC = 25
# A refresh that shrinks a cached feed of >= this many rows below this fraction is treated as a schema break
_SHRINK_GUARD_MIN_ROWS = 100
_SHRINK_GUARD_RATIO = 0.5
USER_AGENT = "RespiViz-Briefings/1.0 (+https://github.com/cdcepi)"

# Two-digit US FIPS -> HHS Region number (1..10)
US_FIPS_TO_HHS: Dict[str, int] = {
    fips: int(STATE_TO_HHS_REGION[info["abbr"]])
    for fips, info in US_STATES_REF.items()
    if fips != "US" and info.get("abbr") in STATE_TO_HHS_REGION
}

_US_EXTRA_NAME_ALIASES: Dict[str, str] = {
    "united states": "US",
    "usa": "US",
    "national": "US",
    "nat": "US",
    "us": "US",
    "virgin islands": "78",
    "u.s. virgin islands": "78",
    "district of columbia": "11",
    "washington, d.c.": "11",
    "washington dc": "11",
    "new york city": "36",
    "nyc": "36",
}

_EU_EXTRA_ISO2_ALIASES: Dict[str, str] = {
    "EL": "GR",
    "UK": "GB",
}
_EU_NAME_TO_ISO2: Dict[str, str] = {
    info["name"].lower(): code
    for code, info in EUROPE_REF.items()
    if info.get("name")
}
_EU_NAME_TO_ISO2.update({
    "czech republic": "CZ",
    "united kingdom of great britain and northern ireland": "GB",
    "russian federation": "RU",
    "moldova": "MD",
    "republic of moldova": "MD",
    "türkiye": "TR",
    "turkiye": "TR",
})


WHO_NH_VACCINE_REFERENCE: List[Dict[str, Any]] = [
    {
        "season": "2026-27",
        "pathogen": "Influenza",
        "subtype": "A(H1N1)pdm09",
        "egg_strain": "A/Missouri/11/2025 (H1N1)pdm09-like",
        "cell_strain": "A/Missouri/11/2025 (H1N1)pdm09-like",
        "authority": "WHO NH (Feb 27, 2026)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2026-2027-northern-hemisphere-influenza-season",
    },
    {
        "season": "2026-27",
        "pathogen": "Influenza",
        "subtype": "A(H3N2)",
        "egg_strain": "A/Darwin/1454/2025 (H3N2)-like",
        "cell_strain": "A/Darwin/1415/2025 (H3N2)-like",
        "authority": "WHO NH (Feb 27, 2026)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2026-2027-northern-hemisphere-influenza-season",
    },
    {
        "season": "2026-27",
        "pathogen": "Influenza",
        "subtype": "B/Victoria",
        "egg_strain": "B/Tokyo/EIS13-175/2025 (B/Victoria)-like",
        "cell_strain": "B/Pennsylvania/14/2025 (B/Victoria)-like",
        "authority": "WHO NH (Feb 27, 2026)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2026-2027-northern-hemisphere-influenza-season",
    },
    {
        "season": "2026-27",
        "pathogen": "COVID-19",
        "subtype": "SARS-CoV-2",
        "egg_strain": "Monovalent XFG (US FDA) / LP.8.1 or contemporary JN.1 lineage (WHO TAG-CO-VAC)",
        "cell_strain": "Monovalent XFG / LP.8.1",
        "authority": "FDA VRBPAC / WHO TAG-CO-VAC",
        "url": "https://www.who.int/groups/technical-advisory-group-on-covid-19-vaccine-composition-(tag-co-vac)",
    },
    {
        "season": "2025-26",
        "pathogen": "Influenza",
        "subtype": "A(H1N1)pdm09",
        "egg_strain": "A/Victoria/4897/2022 (H1N1)pdm09-like",
        "cell_strain": "A/Wisconsin/67/2022 (H1N1)pdm09-like",
        "authority": "WHO NH (Feb 28, 2025)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2025-2026-northern-hemisphere-influenza-season",
    },
    {
        "season": "2025-26",
        "pathogen": "Influenza",
        "subtype": "A(H3N2)",
        "egg_strain": "A/Croatia/10136RV/2023 (H3N2)-like",
        "cell_strain": "A/District of Columbia/27/2023 (H3N2)-like",
        "authority": "WHO NH (Feb 28, 2025)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2025-2026-northern-hemisphere-influenza-season",
    },
    {
        "season": "2025-26",
        "pathogen": "Influenza",
        "subtype": "B/Victoria",
        "egg_strain": "B/Austria/1359417/2021 (B/Victoria)-like",
        "cell_strain": "B/Austria/1359417/2021 (B/Victoria)-like",
        "authority": "WHO NH (Feb 28, 2025)",
        "url": "https://www.who.int/publications/m/item/recommended-composition-of-influenza-virus-vaccines-for-use-in-the-2025-2026-northern-hemisphere-influenza-season",
    },
    {
        "season": "2025-26",
        "pathogen": "COVID-19",
        "subtype": "SARS-CoV-2",
        "egg_strain": "Monovalent LP.8.1 (JN.1 lineage)",
        "cell_strain": "Monovalent LP.8.1",
        "authority": "WHO TAG-CO-VAC / US FDA",
        "url": "https://www.who.int/groups/technical-advisory-group-on-covid-19-vaccine-composition-(tag-co-vac)",
    },
]


FEED_SPECS: Dict[str, Dict[str, Any]] = {
    "cdc_nwss": {
        "label": "CDC NWSS Wastewater",
        "source_url": "https://data.cdc.gov/resource/atcp-73re.json",
        "ttl_hours": 24.0,
        "version": 3,  # v2: median of site WVALs instead of the mean; v3: column renamed mean_wval -> wval
        "scope": "US",
        "description": "State and national wastewater viral activity levels for Influenza A, SARS-CoV-2, and RSV.",
    },
    "cdc_cfa_rt": {
        "label": "CDC CFA Rt Epidemic Trends",
        "source_url": "https://data.cdc.gov/resource/5dqz-y4ea.json",
        "ttl_hours": 24.0,
        "scope": "US",
        "description": "Real-time time-varying reproduction number (Rt) and growth probability by state.",
    },
    "cdc_nssp_ed": {
        "label": "CDC NSSP Emergency Dept. Visits",
        "source_url": "https://data.cdc.gov/resource/vutn-jzwm.json",
        "ttl_hours": 24.0,
        "scope": "US",
        "description": "Weekly share of ED visits associated with Influenza, COVID-19, RSV, and Combined ARI.",
    },
    "cdc_nrevss": {
        "label": "CDC NREVSS Lab Positivity",
        "source_url": "https://data.cdc.gov/resource/seuz-s2cv.json",
        "ttl_hours": 24.0,
        "scope": "US",
        "description": "National sentinel laboratory percent positivity for COVID-19 and RSV.",
    },
    "delphi_fluview": {
        "label": "CMU Delphi FluView Clinical",
        "source_url": "https://api.delphi.cmu.edu/epidata/fluview_clinical/",
        "ttl_hours": 24.0,
        "scope": "US",
        "description": "Clinical laboratory influenza specimen totals, Influenza A/B detections, and % positivity by HHS region.",
    },
    "who_flunet": {
        "label": "WHO RespiMart FluNet",
        "source_url": "https://xmart-api-public.who.int/FLUMART/VIW_FNT",
        "ttl_hours": 24.0,
        "version": 3,  # v2: positivity only from reports with a tested denominator; v3: every country, paged, 4 years
        "scope": "Global",
        "description": "Weekly virological detections for Influenza A(H1N1)pdm09, A(H3N2), A(unsubtyped), B, and RSV, every reporting country.",
    },
    "ukhsa_resp": {
        "label": "UKHSA Respiratory Surveillance",
        "source_url": "https://api.ukhsa-dashboard.data.gov.uk/",
        "ttl_hours": 24.0,
        "scope": "GB",
        "description": "England/UK weekly PCR testing positivity for Influenza, COVID-19, and RSV.",
    },
    "nextstrain_clades": {
        "label": "Nextstrain Clades (NA & Europe)",
        "source_url": "https://data.nextstrain.org/",
        "ttl_hours": 12.0,
        "scope": "US+EU",
        "description": "Regional circulating clade/subclade frequencies for Influenza A(H3N2), A(H1N1)pdm09, and SARS-CoV-2.",
    },
    "ecdc_erviss": {
        "label": "ECDC ERVISS Surveillance",
        "source_url": "https://github.com/EU-ECDC/Respiratory_viruses_weekly_data",
        "ttl_hours": 24.0,
        "scope": "EU",
        "description": "European sentinel test positivity (Influenza, SARS-CoV-2, RSV), primary care ILI/ARI consultation rates, and SARI hospitalization rates.",
    },
    "drc_ebola_ocha": {
        "label": "OCHA / INRB-UMIE DRC Ebola",
        "source_url": "https://data.humdata.org/dataset/republique-democratique-du-congo-cas-et-deces-d-ebola",
        "ttl_hours": 6.0,
        "scope": "CD",
        "description": "Consolidated DRC Ministry of Health and INRB-UMIE situation report series via OCHA HDX (national and health-zone cases, deaths, and contacts).",
    },
    "who_don_drc": {
        "label": "WHO Disease Outbreak News (DRC Ebola)",
        "source_url": "https://www.who.int/emergencies/disease-outbreak-news",
        "ttl_hours": 12.0,
        "scope": "CD",
        "description": "Official WHO Disease Outbreak News (DON) situation reports, risk assessments, epidemiology summaries, and cross-border advisories for DRC Bundibugyo Ebola.",
    },
    "bdbv_delays": {
        "label": "BDBV Hub Reporting Delays",
        "source_url": "https://bdbv-modeling-hub.s3.amazonaws.com/auxiliary-data/weekly-reporting-delays-by-province.csv",
        "ttl_hours": 12.0,
        "scope": "CD",
        "description": "Symptom-onset-to-report delay distribution (median, P75, P90 days) by DRC province and week for tracking recent surveillance backfill.",
    },
    # Feeds below serve the indicator store (core/indicators); briefings do not read them yet.
    "who_fluid": {
        "label": "WHO FluID",
        "source_url": "https://xmart-api-public.who.int/FLUMART/VIW_FID_EPI",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "Global",
        "description": "Weekly ILI, ARI and SARI cases with outpatient, inpatient and population denominators, by age group, "
                       "and WHO's qualitative intensity, trend, spread and impact, for every reporting country.",
        "accumulate": "week_start",
    },
    "who_dengue": {
        "label": "WHO Global Dengue Surveillance",
        "source_url": "https://xmart-api-public.who.int/ARBOV/V_DENGUE_GLOBAL_VALIDATED_PUBLIC",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "Global",
        "description": "Weekly or monthly dengue cases, confirmed and severe cases, and deaths, with population, by country (WHO validated).",
    },
    "rki_resp": {
        "label": "RKI respiratory surveillance (Germany)",
        "source_url": "https://github.com/robert-koch-institut",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "DE",
        "description": "Notified influenza and RSV cases and incidence, and ARE consultation incidence, for Germany and its 16 states by age group.",
    },
    "cdc_nndss": {
        "label": "CDC NNDSS notifiable diseases",
        "source_url": "https://data.cdc.gov/resource/x9gk-5huc.json",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "US",
        "description": "Weekly provisional cases of about 120 nationally notifiable infectious diseases by state, New York City and US territory.",
        "accumulate": "week_start",
    },
    "who_measles": {
        "label": "WHO provisional measles and rubella",
        "source_url": "https://immunizationdata.who.int/docs/librariesprovider21/measles-and-rubella/404-table-web-epi-curve-data.xlsx",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "Global",
        "description": "Monthly measles and rubella cases reported to WHO by country (suspected, clinically compatible, epidemiologically linked, laboratory-confirmed).",
    },
    "infodengue_br": {
        "label": "InfoDengue (Brazil)",
        "source_url": "https://info.dengue.mat.br/api/alertcity",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "BR",
        "description": "Weekly dengue and chikungunya notifications, nowcast estimates, Rt and alert level for every Brazilian city of 100,000 people or more.",
        "accumulate": "week_start",
    },
    "cdc_nhsn_hrd": {
        "label": "CDC NHSN hospital respiratory data",
        "source_url": "https://data.cdc.gov/resource/ua7e-t2fy.json",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "US",
        "description": "Weekly COVID-19, influenza and RSV hospital admissions by age, patients in hospital and ICU, and share of inpatient beds, by state.",
    },
    "cdc_respnet": {
        "label": "CDC RESP-NET hospitalization rates",
        "source_url": "https://data.cdc.gov/resource/kvib-3txy.json",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "US",
        "description": "Weekly laboratory-confirmed COVID-19, influenza and RSV hospitalization rates per 100,000 in the COVID-NET, FluSurv-NET and RSV-NET catchments, by state and age.",
    },
    "cdc_ww_targeted": {
        "label": "CDC wastewater detections (measles, H5, mpox)",
        "source_url": "https://data.cdc.gov/resource/akvg-8vrb.json",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "US",
        "description": "Weekly share of wastewater sampling sites detecting measles virus, avian influenza A(H5) or mpox (by clade), by state.",
        "accumulate": "week_start",
    },
    "who_gho": {
        "label": "WHO Global Health Observatory",
        "source_url": "https://ghoapi.azureedge.net/api/",
        "ttl_hours": 168.0,
        "version": 1,
        "scope": "Global",
        "description": "Annual reported cases of vaccine-preventable and neglected tropical diseases, TB, malaria and HIV estimates, and vaccination coverage, by country.",
    },
    "phac_rvdss": {
        "label": "PHAC respiratory virus detections (Canada)",
        "source_url": "https://health-infobase.canada.ca/src/data/respiratory-virus-detections/RVD_WeeklyData.csv",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "CA",
        "description": "Weekly laboratory tests and detections of ten respiratory viruses by Canadian province, territory and region (current season, kept across seasons).",
        "accumulate": "week_end",
    },
    "who_covid": {
        "label": "WHO COVID-19 cases and deaths",
        "source_url": "https://srhdpeuwpubsa.blob.core.windows.net/whdh/COVID/WHO-COVID-19-global-data.csv",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "Global",
        "description": "Weekly COVID-19 cases and deaths reported to WHO by every country since January 2020.",
    },
    "nchs_deaths": {
        "label": "CDC NCHS provisional deaths",
        "source_url": "https://data.cdc.gov/resource/r8kw-7aab.json",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "US",
        "description": "Weekly provisional death counts from death certificates: COVID-19, influenza, pneumonia and all causes, by state.",
    },
    "sentinelles_fr": {
        "label": "Réseau Sentinelles (France)",
        "source_url": "https://www.sentiweb.fr/datasets/all/",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "FR",
        "description": "Weekly GP consultation incidence for influenza-like illness, acute respiratory infection, chickenpox and acute diarrhoea, "
                       "nationally and by former region, with confidence intervals.",
    },
    "foph_ch": {
        "label": "FOPH infectious diseases (Switzerland)",
        "source_url": "https://www.idd.bag.admin.ch/api/v1/export/latest/",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "CH",
        "description": "Mandatory notifications of about 20 diseases by canton (weekly for influenza and COVID-19, monthly for the rest), "
                       "and Sentinella GP consultations for influenza-like illness and Lyme disease.",
    },
    "ukhsa_more": {
        "label": "UKHSA dashboard (England and regions)",
        "source_url": "https://api.ukhsa-dashboard.data.gov.uk/themes/infectious_disease/sub_themes/",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "England",
        "description": "Weekly test positivity for seven respiratory viruses, flu and RSV hospital and ICU admission rates by age, "
                       "COVID-19 deaths, measles cases, scarlet fever consultations and invasive group A strep, for England and its regions.",
    },
    "chp_hk": {
        "label": "Hong Kong CHP (Flu Express and notifiable diseases)",
        "source_url": "https://www.chp.gov.hk/files/misc/",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "HK",
        "description": "Weekly influenza indicators from Flu Express (ILI rates, positivity by subtype, admission rates by age, severe cases) "
                       "and monthly notifications of about 60 infectious diseases since 2010.",
    },
    "cdc_fluvax": {
        "label": "CDC FluVaxView influenza vaccination coverage",
        "source_url": "https://data.cdc.gov/resource/vh55-3he6.json",
        "ttl_hours": 72.0,
        "version": 1,
        "scope": "US",
        "description": "Cumulative seasonal influenza vaccination coverage by month of the season, by state, HHS region and age.",
    },
    "phs_scot": {
        "label": "Public Health Scotland viral respiratory surveillance",
        "source_url": "https://www.opendata.nhs.scot/dataset/viral-respiratory-diseases-including-influenza-and-covid-19-data-in-scotland",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "Scotland",
        "description": "Weekly laboratory-confirmed cases and hospital admissions for eleven respiratory pathogens, test positivity, "
                       "ICU admissions and inpatients, for Scotland, its NHS boards and age groups.",
    },
    "jihs_idwr": {
        "label": "Japan IDWR (JIHS)",
        "source_url": "https://id-info.jihs.go.jp/en/surveillance/idwr/rapid/",
        "ttl_hours": 24.0,
        "version": 1,
        "scope": "JP",
        "accumulate": "week_start",
        "description": "Japan's weekly infectious disease surveillance by prefecture: sentinel reports of about twenty diseases "
                       "(influenza, RSV, COVID-19, hand, foot and mouth disease, ...) with cases per sentinel, acute respiratory "
                       "infection, and weekly notifications of about ninety notifiable diseases. Backfills from 2023 once, then "
                       "refetches recent weeks.",
    },
}

FEED_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "cdc_nwss": {
        "location_id": pl.Utf8,
        "location_name": pl.Utf8,
        "pathogen": pl.Utf8,
        "week_end": pl.Utf8,
        "wval": pl.Float64,  # median of site WVALs (state, nation); the site-weighted mean of state medians if is_national_agg
        "sites": pl.Int64,
        "is_national_agg": pl.Boolean,
    },
    "cdc_cfa_rt": {
        "location_id": pl.Utf8,
        "location_name": pl.Utf8,
        "pathogen": pl.Utf8,
        "date": pl.Utf8,
        "as_of": pl.Utf8,
        "median": pl.Float64,
        "lower": pl.Float64,
        "upper": pl.Float64,
        "p_growing": pl.Float64,
        "category": pl.Utf8,
    },
    "cdc_nssp_ed": {
        "location_id": pl.Utf8,
        "location_name": pl.Utf8,
        "pathogen": pl.Utf8,
        "week_end": pl.Utf8,
        "percent_visits": pl.Float64,
    },
    "cdc_nrevss": {
        "location_id": pl.Utf8,
        "region_label": pl.Utf8,
        "pathogen": pl.Utf8,
        "week_end": pl.Utf8,
        "percent_positivity": pl.Float64,
    },
    "delphi_fluview": {
        "region": pl.Utf8,
        "hhs_region": pl.Int64,
        "epiweek": pl.Int64,
        "week_end": pl.Utf8,
        "release_date": pl.Utf8,
        "total_specimens": pl.Int64,
        "total_a": pl.Int64,
        "total_b": pl.Int64,
        "percent_positive": pl.Float64,
        "percent_a": pl.Float64,
        "percent_b": pl.Float64,
    },
    "who_flunet": {
        "location_id": pl.Utf8,
        "country_name": pl.Utf8,
        "who_region": pl.Utf8,
        "week_start": pl.Utf8,
        "spec_processed": pl.Int64,
        "ah1n1pdm09": pl.Int64,
        "ah3n2": pl.Int64,
        "a_unsubtyped": pl.Int64,
        "inf_a": pl.Int64,
        "inf_b": pl.Int64,
        "inf_all": pl.Int64,
        "rsv": pl.Int64,
        "rsv_processed": pl.Int64,
        # Positivity numerator/denominator pairs, summed only over source reports (sentinel, non-sentinel,
        # ...) that give both, with positives <= tested. Detection counts above include every report, so
        # e.g. inf_all / spec_processed can exceed 100% when non-sentinel labs report positives only.
        "flu_pos_num": pl.Int64,
        "flu_pos_den": pl.Int64,
        "rsv_pos_num": pl.Int64,
        "rsv_pos_den": pl.Int64,
    },
    "ukhsa_resp": {
        "location_id": pl.Utf8,
        "geography": pl.Utf8,
        "pathogen": pl.Utf8,
        "metric": pl.Utf8,
        "week_end": pl.Utf8,
        "value": pl.Float64,
    },
    "nextstrain_clades": {
        "pathogen": pl.Utf8,
        "subtype": pl.Utf8,
        "region": pl.Utf8,
        "date": pl.Utf8,
        "clade": pl.Utf8,
        "frequency": pl.Float64,
    },
    "ecdc_erviss": {
        "location_id": pl.Utf8,
        "country_name": pl.Utf8,
        "indicator": pl.Utf8,
        "pathogen": pl.Utf8,
        "week_end": pl.Utf8,
        "value": pl.Float64,
        "unit": pl.Utf8,
    },
    "drc_ebola_ocha": {
        "location_level": pl.Utf8,
        "location_code": pl.Utf8,
        "location_name": pl.Utf8,
        "date": pl.Utf8,
        "measure": pl.Utf8,
        "classification": pl.Utf8,
        "value": pl.Float64,
        "source": pl.Utf8,
    },
    "who_don_drc": {
        "don_id": pl.Utf8,
        "url_name": pl.Utf8,
        "title": pl.Utf8,
        "date": pl.Utf8,
        "url": pl.Utf8,
        "overview": pl.Utf8,
        "summary": pl.Utf8,
        "epidemiology": pl.Utf8,
        "assessment": pl.Utf8,
        "response": pl.Utf8,
        "advice": pl.Utf8,
    },
    "bdbv_delays": {
        "location_name": pl.Utf8,
        "date": pl.Utf8,
        "as_of": pl.Utf8,
        "median_days": pl.Float64,
        "p75_days": pl.Float64,
        "p90_days": pl.Float64,
        "n_cases": pl.Int64,
    },
    "who_fluid": {
        "country_code": pl.Utf8,  # ISO 3166-1 alpha-3
        "country_name": pl.Utf8,
        "who_region": pl.Utf8,
        "week_start": pl.Utf8,
        "age_group": pl.Utf8,  # "all", "0-4", "65+", "unknown", ...
        "ili_case": pl.Int64,
        "ili_outpatients": pl.Int64,
        "ili_pop_cov": pl.Int64,
        "ari_case": pl.Int64,
        "ari_outpatients": pl.Int64,
        "ari_pop_cov": pl.Int64,
        "sari_case": pl.Int64,
        "sari_inpatients": pl.Int64,
        "sari_pop_cov": pl.Int64,
        "sari_deaths": pl.Int64,
        "intensity": pl.Int64,  # 1 low or moderate, 2 high, 3 very high (0 = no information, stored as null)
        "trend": pl.Int64,  # 1 decreasing, 2 unchanged, 3 increasing
        "geospread": pl.Int64,  # 1 no activity, 2 localized, 3 regional, 4 widespread
        "impact": pl.Int64,  # 1 low, 2 moderate, 3 severe
    },
    "who_dengue": {
        "country_code": pl.Utf8,  # ISO 3166-1 alpha-3
        "country_name": pl.Utf8,
        "who_region": pl.Utf8,
        "cadence": pl.Utf8,  # "week" or "month"
        "period_start": pl.Utf8,
        "period_end": pl.Utf8,
        "cases": pl.Int64,
        "confirmed_cases": pl.Int64,
        "severe_cases": pl.Int64,
        "deaths": pl.Int64,
        "population": pl.Int64,
    },
    "rki_resp": {
        "dataset": pl.Utf8,  # flu_cases | rsv_cases | are_consultations
        "region_id": pl.Utf8,  # "00" Germany, "01".."16" states (AGS)
        "region_name": pl.Utf8,
        "age_group": pl.Utf8,  # "all", "0-4", "60+", "unknown", ...
        "week_start": pl.Utf8,  # Monday of the ISO week
        "cases": pl.Int64,
        "rate": pl.Float64,  # per 100,000 population (incidence; ARE: consultations)
    },
    "cdc_nndss": {
        "location": pl.Utf8,  # reporting area as NNDSS names it: a state, "New York City", a territory, "U.S. Residents"
        "label": pl.Utf8,  # NNDSS condition label (core/indicators/_nndss_labels.py)
        "week_start": pl.Utf8,  # MMWR week, Sunday
        "cases": pl.Int64,  # current-week count as published that week; "-" (no reported cases) is 0
    },
    "cdc_nhsn_hrd": {
        "location": pl.Utf8,  # "USA", a state's USPS code, or "Region N" (HHS)
        "week_end": pl.Utf8,  # Saturday
        "pathogen": pl.Utf8,  # covid19 | flu | rsv
        "metric": pl.Utf8,  # admissions | patients | icu_patients | bed_share
        "age": pl.Utf8,  # "all", "0-4", "5-17", "18-49", "50-64", "65-74", "75+", "unknown"
        "value": pl.Float64,
    },
    "cdc_respnet": {
        "network": pl.Utf8,  # COVID-NET | FluSurv-NET | RSV-NET | Combined
        "location": pl.Utf8,  # a state, or "Overall" (the whole catchment)
        "week_end": pl.Utf8,
        "age": pl.Utf8,  # "all", "<1", "0-4", "65+", "18+", "0-17", ...
        "rate_type": pl.Utf8,  # observed | age_adjusted
        "rate": pl.Float64,  # per 100,000 catchment population
    },
    "cdc_ww_targeted": {
        "pathogen": pl.Utf8,  # measles | flu.a.h5 | mpox
        "strata": pl.Utf8,  # "" or "clade=i" / "clade=ii" for mpox
        "location": pl.Utf8,  # USPS code, or "US"
        "week_start": pl.Utf8,  # MMWR week, Sunday
        "sites": pl.Int64,  # sites with a sample that week
        "sites_detected": pl.Int64,  # of which with the target detected in any sample
    },
    "who_gho": {
        "code": pl.Utf8,  # GHO indicator code
        "country_code": pl.Utf8,  # ISO 3166-1 alpha-3
        "year": pl.Int64,
        "value": pl.Float64,
        "low": pl.Float64,
        "high": pl.Float64,
    },
    "phac_rvdss": {
        "region": pl.Utf8,
        "province": pl.Utf8,  # a province or territory, a region, or "Canada"
        "week_end": pl.Utf8,  # Saturday
        "virus": pl.Utf8,  # ADV, EV/RV, HCoV, HMPV, HPIV, Influenza, Influenza A, Influenza B, RSV, SARS-CoV-2
        "tests": pl.Int64,
        "detections": pl.Int64,
    },
    "who_covid": {
        "country_code": pl.Utf8,  # ISO 3166-1 alpha-2 (WHO's own codes for a few territories)
        "week_end": pl.Utf8,  # Sunday that closes the reporting week
        "cases": pl.Int64,
        "deaths": pl.Int64,
    },
    "nchs_deaths": {
        "state": pl.Utf8,  # a state, "New York City" (left out of "New York"), Puerto Rico, or "United States"
        "week_end": pl.Utf8,  # MMWR week, Saturday
        "cause": pl.Utf8,  # covid19 | influenza | pneumonia | pic (pneumonia, influenza or COVID-19) | all
        "deaths": pl.Int64,  # counts of 1-9 are suppressed by NCHS and come through as no row
        "as_of": pl.Utf8,
    },
    "sentinelles_fr": {
        "indicator": pl.Int64,  # 3 ILI, 6 chickenpox, 7 acute diarrhoea, 25 ARI
        "geo": pl.Utf8,  # "FR", or a pre-2016 region's INSEE code
        "geo_name": pl.Utf8,
        "week_start": pl.Utf8,  # ISO week, Monday
        "cases": pl.Int64,  # estimated consultations
        "cases_low": pl.Int64,
        "cases_high": pl.Int64,
        "rate": pl.Float64,  # per 100,000
        "rate_low": pl.Float64,
        "rate_high": pl.Float64,
    },
    "foph_ch": {
        "dataset": pl.Utf8,  # e.g. INFLUENZA_oblig, LYME_sentinella
        "metric": pl.Utf8,  # cases | consultations
        "cadence": pl.Utf8,  # week | month
        "period_start": pl.Utf8,
        "georegion": pl.Utf8,  # CH, FL, CHFL (both, where FOPH gives no Swiss total), a canton, or a Sentinella region
        "agegroup": pl.Utf8,  # "all", "0-4", "65+", ...
        "type": pl.Utf8,  # "all", or A / B for influenza
        "value": pl.Float64,
        "inc_value": pl.Float64,  # per 100,000
        "share": pl.Float64,  # Sentinella: % of consultations
        "complete": pl.Boolean,
    },
    "ukhsa_more": {
        "metric": pl.Utf8,  # UKHSA metric id, e.g. hMPV_testing_positivityByWeek
        "geography": pl.Utf8,  # "England" or a UKHSA region
        "geography_code": pl.Utf8,  # ONS code (E92000001, E12000007, ...)
        "date": pl.Utf8,  # week start (Monday) for ...ByWeek metrics; for ONS deaths, the registration week end
        "age": pl.Utf8,  # "all", or UKHSA's band ("00-04", "85+")
        "value": pl.Float64,
        "in_delay": pl.Boolean,  # UKHSA: still inside the reporting-delay period
    },
    "chp_hk": {
        "dataset": pl.Utf8,  # flu_express | notifiable
        "name": pl.Utf8,  # Flu Express column, or the notifiable disease as CHP names it
        "period_start": pl.Utf8,
        "period_end": pl.Utf8,
        "value": pl.Float64,
    },
    "cdc_fluvax": {
        "geography": pl.Utf8,  # a state, "United States", "Region N", or a local area such as "NY-City of New York"
        "season": pl.Utf8,  # "2025-26"
        "month_start": pl.Utf8,  # the coverage is cumulative through the end of this month
        "age": pl.Utf8,  # FluVaxView's age group, e.g. ">=6 Months", "18-49 Years"
        "coverage": pl.Float64,  # %
        "lower": pl.Float64,
        "upper": pl.Float64,
        "sample_size": pl.Int64,
    },
    "phs_scot": {
        "dataset": pl.Utf8,  # cases | admissions | positivity | icu | beds (the NHS board and age tables fold into these)
        "pathogen": pl.Utf8,  # PHS's name, e.g. "Influenza (All)", "HMPV"
        "geo_code": pl.Utf8,  # S92000003 (Scotland) or an NHS board code
        "geo_name": pl.Utf8,
        "age": pl.Utf8,  # "all" or PHS's age group ("1 to 4", "75+")
        "week_start": pl.Utf8,
        "value": pl.Float64,  # cases, admissions, positivity %, or 7-day average inpatients
        "rate": pl.Float64,  # per 100,000, where given
        "positive": pl.Int64,
        "tested": pl.Int64,
    },
    "jihs_idwr": {
        "table": pl.Utf8,  # sentinel | ari | notifiable
        "prefecture": pl.Utf8,  # English name, or "Total No." for Japan
        "disease": pl.Utf8,
        "week_start": pl.Utf8,  # Monday of the ISO week
        "cases": pl.Int64,
        "per_sentinel": pl.Float64,  # sentinel tables only
    },
    "infodengue_br": {
        "geocode": pl.Utf8,  # IBGE 7-digit municipality code
        "city": pl.Utf8,
        "uf": pl.Utf8,  # state abbreviation
        "disease": pl.Utf8,  # dengue | chikungunya
        "week_start": pl.Utf8,  # epidemiological week, Sunday
        "cases": pl.Int64,  # notified cases, incomplete for recent weeks
        "cases_est": pl.Float64,  # InfoDengue nowcast of cases, with its interval
        "cases_est_min": pl.Float64,
        "cases_est_max": pl.Float64,
        "rt": pl.Float64,
        "alert_level": pl.Int64,  # 1 green, 2 yellow, 3 orange, 4 red
        "population": pl.Int64,
    },
    "who_measles": {
        "country_code": pl.Utf8,  # ISO 3166-1 alpha-3
        "country_name": pl.Utf8,
        "who_region": pl.Utf8,
        "month_start": pl.Utf8,
        "measles_suspected": pl.Int64,
        "measles_clinical": pl.Int64,
        "measles_epi_linked": pl.Int64,
        "measles_lab_confirmed": pl.Int64,
        "measles_total": pl.Int64,  # clinically compatible + epi-linked + laboratory-confirmed
        "rubella_clinical": pl.Int64,
        "rubella_epi_linked": pl.Int64,
        "rubella_lab_confirmed": pl.Int64,
        "rubella_total": pl.Int64,
        "discarded": pl.Int64,
    },
}


# ---------------------------------------------------------------------------
# Normalization & HTTP helpers
# ---------------------------------------------------------------------------


def _empty_df(feed_id: str) -> pl.DataFrame:
    return pl.DataFrame(schema=FEED_SCHEMAS[feed_id])


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return f if f == f else None
    except (TypeError, ValueError):
        return None


def _safe_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        return int(round(float(val)))
    except (TypeError, ValueError):
        return None


def _iso_date_str(val: Any) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if len(s) >= 10 and s[4] == "-" and s[7] == "-":
        try:
            date.fromisoformat(s[:10])
            return s[:10]
        except ValueError:
            return None
    return None


def _decimal_year_to_iso(dec_year: float) -> str:
    """Convert Nextstrain decimal year pivot (e.g. 2026.8808) -> YYYY-MM-DD."""
    year = int(dec_year)
    frac = max(0.0, float(dec_year) - year)
    start = date(year, 1, 1)
    days_in_year = 366 if (year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)) else 365
    dt = start + timedelta(days=int(round(frac * days_in_year)))
    return dt.isoformat()


def _epiweek_to_saturday_iso(epiweek: int) -> Optional[str]:
    """Convert MMWR epiweek YYYYWW -> Saturday YYYY-MM-DD."""
    try:
        year = epiweek // 100
        week = epiweek % 100
        if week < 1 or week > 53:
            return None
        jan4 = date(year, 1, 4)
        # MMWR week 1 starts on the Sunday of the week containing Jan 4.
        days_since_sunday = (jan4.weekday() + 1) % 7
        wk1_sun = jan4 - timedelta(days=days_since_sunday)
        wk_sat = wk1_sun + timedelta(days=(week - 1) * 7 + 6)
        return wk_sat.isoformat()
    except (TypeError, ValueError):
        return None


def _iso_yearweek_to_sunday(yw: Any) -> Optional[str]:
    """Convert ISO year-week string 'YYYY-Www' -> Sunday YYYY-MM-DD."""
    s = str(yw or "").strip().upper()
    if "-W" in s:
        parts = s.split("-W", 1)
    elif "W" in s:
        parts = s.split("W", 1)
    else:
        return None
    if len(parts) != 2:
        return None
    try:
        year = int(parts[0])
        week = int(parts[1])
        return date.fromisocalendar(year, week, 7).isoformat()
    except (TypeError, ValueError):
        return None


def normalize_pathogen_name(raw: Any) -> str:
    s = str(raw or "").strip().lower()
    if not s:
        return "other"
    if "influenza" in s or "flu" in s:
        if "b" in s and "virus" not in s and "influenza b" in s:
            return "flu_b"
        return "flu"
    if "covid" in s or "sars-cov-2" in s or "sars" in s or "ncov" in s:
        return "covid-19"
    if "rsv" in s or "respiratory syncytial" in s:
        return "rsv"
    if "combined" in s or "ari" in s or "acute respiratory" in s:
        return "ari"
    return s


def resolve_us_location_id(raw: Any) -> Optional[str]:
    s = str(raw or "").strip()
    if not s:
        return None
    low = s.lower()
    if low in _US_EXTRA_NAME_ALIASES:
        return _US_EXTRA_NAME_ALIASES[low]
    if low in US_NAME_TO_FIPS:
        return US_NAME_TO_FIPS[low]
    up = s.upper()
    if up in US_ABBR_TO_FIPS:
        return US_ABBR_TO_FIPS[up]
    if s in US_STATES_REF:
        return s
    if s.isdigit() and len(s) <= 2:
        padded = s.zfill(2)
        if padded in US_STATES_REF:
            return padded
    return None


def resolve_eu_location_id(iso2: Any, country_name: Any = None) -> Optional[str]:
    code = str(iso2 or "").strip().upper()
    if code:
        code = _EU_EXTRA_ISO2_ALIASES.get(code, code)
        if code in EUROPE_REF or len(code) == 2:
            return code
    name_low = str(country_name or "").strip().lower()
    if name_low in _EU_NAME_TO_ISO2:
        return _EU_NAME_TO_ISO2[name_low]
    return None


def _default_http_get(url: str, timeout: int = DEFAULT_HTTP_TIMEOUT_SEC) -> bytes:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "application/json, */*;q=0.5",  # some static hosts 406 a JSON-only Accept on CSV files
            "Accept-Encoding": "gzip",
        },
    )
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read()
        enc = (resp.headers.get("Content-Encoding") or "").lower()
        if "gzip" in enc or raw[:2] == b"\x1f\x8b":
            return gzip.decompress(raw)
        return raw


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
        tmp_name = tmp.name
    os.replace(tmp_name, path)


def _accumulate_history(fid: str, df: pl.DataFrame, cached: Path) -> pl.DataFrame:
    """For a feed whose source serves a rolling window ("accumulate": its date column), keep the cached rows that
    are older than anything in the new pull, so history builds up past the window. Rows inside the new window
    always come from the new pull, so revisions and deletions there still land."""
    col = FEED_SPECS.get(fid, {}).get("accumulate")
    if not col or col not in df.columns or df.height == 0:
        return df
    try:
        old = pl.read_parquet(cached)
    except Exception:  # unreadable cache: start over from the new pull
        logger.warning("Briefing feed %s: cached file unreadable; history not carried over", fid)
        return df
    if old.columns != df.columns or old.schema != df.schema:
        return df
    first = df[col].drop_nulls().min()
    if first is None:
        return df
    older = old.filter(pl.col(col) < first)
    return pl.concat([older, df]) if older.height else df


def _atomic_write_parquet(df: pl.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=str(path.parent),
        prefix=f".{path.stem}.",
        suffix=".parquet.tmp",
        delete=False,
    ) as tmp:
        tmp_name = tmp.name
    try:
        df.write_parquet(tmp_name)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Individual Live API Fetchers (pure bytes -> Polars DataFrame)
# ---------------------------------------------------------------------------


def _cutoff_date_str(days: int) -> str:
    return (date.today() - timedelta(days=days)).isoformat()


def _nwss_query_url(cutoff: str, *, by_state: bool) -> str:
    # Site WVALs are ratios to each site's own baseline and are unbounded: a site with a near-zero baseline
    # reports values in the millions. CDC summarizes states and the nation by the median of site WVALs, so
    # we do too; a mean let a single site turn a state's level into 884,731.
    group = "state_territory,pathogen_target,week_end" if by_state else "pathogen_target,week_end"
    params = urllib.parse.urlencode({
        "$select": f"{group},median(site_wval::number) as wval,count(site) as sites",
        "$where": f"week_end >= '{cutoff}'",
        "$group": group,
        "$order": "week_end DESC",
        "$limit": 50000,
    })
    return f"https://data.cdc.gov/resource/atcp-73re.json?{params}"


def fetch_cdc_nwss(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    cutoff = _cutoff_date_str(240)
    payload = json.loads(http_get(_nwss_query_url(cutoff, by_state=True), DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8"))
    rows: List[Dict[str, Any]] = []
    seen_us: set[tuple[str, str]] = set()
    for rec in payload:
        if not isinstance(rec, dict):
            continue
        loc_raw = rec.get("state_territory")
        loc_id = resolve_us_location_id(loc_raw)
        if not loc_id:
            continue
        wk = _iso_date_str(rec.get("week_end"))
        val = _safe_float(rec.get("wval"))
        if not wk or val is None:
            continue
        pathogen = normalize_pathogen_name(rec.get("pathogen_target"))
        sites = _safe_int(rec.get("sites")) or 0
        loc_name = US_STATES_REF.get(loc_id, {}).get("name") or str(loc_raw)
        is_nat = loc_id == "US"
        if is_nat:
            seen_us.add((pathogen, wk))
        rows.append({
            "location_id": loc_id,
            "location_name": loc_name,
            "pathogen": pathogen,
            "week_end": wk,
            "wval": val,
            "sites": sites,
            "is_national_agg": False,
        })

    if not rows:
        return _empty_df("cdc_nwss")

    # National level: the median over every site in the country, as CDC computes it. If that request
    # fails, fall back below to a site-weighted mean of the state medians (flagged is_national_agg).
    try:
        nat_payload = json.loads(
            http_get(_nwss_query_url(cutoff, by_state=False), DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8")
        )
    except Exception as exc:
        logger.warning("CDC NWSS national median request failed; using state-median aggregate: %s", exc)
        nat_payload = []
    for rec in nat_payload if isinstance(nat_payload, list) else []:
        if not isinstance(rec, dict) or rec.get("state_territory"):
            continue
        wk = _iso_date_str(rec.get("week_end"))
        val = _safe_float(rec.get("wval"))
        if not wk or val is None:
            continue
        pathogen = normalize_pathogen_name(rec.get("pathogen_target"))
        if (pathogen, wk) in seen_us:
            continue
        seen_us.add((pathogen, wk))
        rows.append({
            "location_id": "US",
            "location_name": "United States",
            "pathogen": pathogen,
            "week_end": wk,
            "wval": val,
            "sites": _safe_int(rec.get("sites")) or 0,
            "is_national_agg": False,
        })

    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["cdc_nwss"])
    # Synthesize a site-weighted national aggregate for any week the national query did not cover
    state_df = df.filter(pl.col("location_id") != "US")
    if state_df.height > 0:
        agg = (
            state_df
            .with_columns(
                pl.when(pl.col("sites") > 0).then(pl.col("sites")).otherwise(1).alias("_w")
            )
            .group_by(["pathogen", "week_end"])
            .agg([
                ((pl.col("wval") * pl.col("_w")).sum() / pl.col("_w").sum()).alias("wval"),
                pl.col("sites").sum().cast(pl.Int64).alias("sites"),
            ])
            .with_columns([
                pl.lit("US").alias("location_id"),
                pl.lit("United States").alias("location_name"),
                pl.lit(True).alias("is_national_agg"),
            ])
            .select(list(FEED_SCHEMAS["cdc_nwss"].keys()))
        )
        if seen_us:
            seen_df = pl.DataFrame([{"pathogen": p, "week_end": w} for (p, w) in seen_us])
            agg = agg.join(seen_df, on=["pathogen", "week_end"], how="anti")
        if agg.height > 0:
            df = pl.concat([df, agg], how="vertical")

    return df.sort(["pathogen", "location_id", "week_end"], descending=[False, False, True])


def fetch_cdc_cfa_rt(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    cutoff = _cutoff_date_str(120)
    params = urllib.parse.urlencode({
        "$where": f"date >= '{cutoff}T00:00:00'",
        "$order": "date DESC",
        "$limit": 50000,
    })
    url = f"https://data.cdc.gov/resource/5dqz-y4ea.json?{params}"
    payload = json.loads(http_get(url, DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8"))
    best: Dict[tuple[str, str, str], Dict[str, Any]] = {}
    for rec in payload:
        if not isinstance(rec, dict):
            continue
        loc_id = resolve_us_location_id(rec.get("state"))
        if not loc_id:
            continue
        dt = _iso_date_str(rec.get("date"))
        as_of = _iso_date_str(rec.get("as_of")) or dt
        median = _safe_float(rec.get("median"))
        if not dt or median is None:
            continue
        pathogen = normalize_pathogen_name(rec.get("disease"))
        key = (loc_id, pathogen, dt)
        prev = best.get(key)
        if prev is not None and (prev["as_of"] or "") >= (as_of or ""):
            continue
        best[key] = {
            "location_id": loc_id,
            "location_name": US_STATES_REF.get(loc_id, {}).get("name") or str(rec.get("state")),
            "pathogen": pathogen,
            "date": dt,
            "as_of": as_of or "",
            "median": median,
            "lower": _safe_float(rec.get("lower")),
            "upper": _safe_float(rec.get("upper")),
            "p_growing": _safe_float(rec.get("p_growing")),
            "category": str(rec.get("category") or "").strip(),
        }
    if not best:
        return _empty_df("cdc_cfa_rt")
    return pl.DataFrame(list(best.values()), schema=FEED_SCHEMAS["cdc_cfa_rt"]).sort(
        ["pathogen", "location_id", "date"], descending=[False, False, True]
    )


def fetch_cdc_nssp_ed(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    cutoff = _cutoff_date_str(240)
    params = urllib.parse.urlencode({
        "$where": f"week_end >= '{cutoff}T00:00:00'",
        "$order": "week_end DESC",
        "$limit": 50000,
    })
    url = f"https://data.cdc.gov/resource/vutn-jzwm.json?{params}"
    payload = json.loads(http_get(url, DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8"))
    rows: List[Dict[str, Any]] = []
    for rec in payload:
        if not isinstance(rec, dict):
            continue
        geo_raw = rec.get("geography")
        loc_id = resolve_us_location_id(geo_raw)
        if not loc_id:
            continue
        wk = _iso_date_str(rec.get("week_end"))
        pct = _safe_float(rec.get("percent_visits"))
        if not wk or pct is None:
            continue
        rows.append({
            "location_id": loc_id,
            "location_name": US_STATES_REF.get(loc_id, {}).get("name") or str(geo_raw),
            "pathogen": normalize_pathogen_name(rec.get("pathogen")),
            "week_end": wk,
            "percent_visits": pct,
        })
    if not rows:
        return _empty_df("cdc_nssp_ed")
    return pl.DataFrame(rows, schema=FEED_SCHEMAS["cdc_nssp_ed"]).sort(
        ["pathogen", "location_id", "week_end"], descending=[False, False, True]
    )


def fetch_cdc_nrevss(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    cutoff = _cutoff_date_str(300)
    params = urllib.parse.urlencode({
        "$where": f"week_end >= '{cutoff}T00:00:00'",
        "$order": "week_end DESC",
        "$limit": 20000,
    })
    url = f"https://data.cdc.gov/resource/seuz-s2cv.json?{params}"
    payload = json.loads(http_get(url, DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8"))
    rows: List[Dict[str, Any]] = []
    for rec in payload:
        if not isinstance(rec, dict):
            continue
        wk = _iso_date_str(rec.get("week_end"))
        pct = _safe_float(rec.get("percent_test_positivity"))
        if not wk or pct is None:
            continue
        raw_reg = rec.get("hhs_region") or rec.get("region") or rec.get("geography") or "United States"
        loc_id = resolve_us_location_id(raw_reg) or str(raw_reg).strip()
        rows.append({
            "location_id": loc_id,
            "region_label": str(raw_reg).strip(),
            "pathogen": normalize_pathogen_name(rec.get("pathogen")),
            "week_end": wk,
            "percent_positivity": pct,
        })
    if not rows:
        return _empty_df("cdc_nrevss")
    return pl.DataFrame(rows, schema=FEED_SCHEMAS["cdc_nrevss"]).sort(
        ["pathogen", "location_id", "week_end"], descending=[False, False, True]
    )


def fetch_delphi_fluview(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    today = date.today()
    start_yr = today.year - 1 if today.month >= 7 else today.year - 2
    end_yr = today.year + 1
    regions = ",".join(["nat", *[f"hhs{i}" for i in range(1, 11)]])
    url = (
        f"https://api.delphi.cmu.edu/epidata/fluview_clinical/"
        f"?regions={regions}&epiweeks={start_yr}40-{end_yr}52"
    )
    payload = json.loads(http_get(url, DEFAULT_HTTP_TIMEOUT_SEC).decode("utf-8"))
    epidata = payload.get("epidata") if isinstance(payload, dict) else None
    if not isinstance(epidata, list):
        return _empty_df("delphi_fluview")
    rows: List[Dict[str, Any]] = []
    for rec in epidata:
        if not isinstance(rec, dict):
            continue
        ew = _safe_int(rec.get("epiweek"))
        reg = str(rec.get("region") or "").strip().lower()
        if not ew or not reg:
            continue
        wk_end = _epiweek_to_saturday_iso(ew)
        if not wk_end:
            continue
        hhs_num: Optional[int] = None
        if reg.startswith("hhs") and reg[3:].isdigit():
            hhs_num = int(reg[3:])
        rows.append({
            "region": "US" if reg == "nat" else reg,
            "hhs_region": hhs_num,
            "epiweek": ew,
            "week_end": wk_end,
            "release_date": _iso_date_str(rec.get("release_date")) or "",
            "total_specimens": _safe_int(rec.get("total_specimens")),
            "total_a": _safe_int(rec.get("total_a")),
            "total_b": _safe_int(rec.get("total_b")),
            "percent_positive": _safe_float(rec.get("percent_positive")),
            "percent_a": _safe_float(rec.get("percent_a")),
            "percent_b": _safe_float(rec.get("percent_b")),
        })
    if not rows:
        return _empty_df("delphi_fluview")
    return pl.DataFrame(rows, schema=FEED_SCHEMAS["delphi_fluview"]).sort(
        ["region", "epiweek"], descending=[False, True]
    )


_DRC_OCHA_CSV_URL = (
    "https://data.humdata.org/dataset/e902b209-b7bc-42f9-893a-294276d7cc62/"
    "resource/f7c9b552-0d41-4559-9fae-c450175fc39c/download/drc_ebola_cases_consolidated.csv"
)
_DRC_OCHA_CKAN_URL = (
    "https://data.humdata.org/api/3/action/package_show?"
    "id=republique-democratique-du-congo-cas-et-deces-d-ebola"
)
_WHO_DON_DRC_URL = (
    "https://www.who.int/api/news/diseaseoutbreaknews?"
    "$top=15&$orderby=PublicationDate%20desc&"
    "$filter=contains(tolower(Title),%27bundibugyo%27)%20or%20"
    "(contains(tolower(Title),%27ebola%27)%20and%20contains(tolower(Title),%27congo%27))"
)
_BDBV_DELAYS_URL = (
    "https://bdbv-modeling-hub.s3.amazonaws.com/auxiliary-data/"
    "weekly-reporting-delays-by-province.csv"
)

_RE_HTML_BLOCK = re.compile(r"</(?:p|div|li|h[1-6]|tr)>|<br\s*/?>", re.IGNORECASE)
_RE_HTML_TAG = re.compile(r"<[^>]+>")


def _decode_bytes(raw: bytes) -> str:
    if raw[:2] == b"\x1f\x8b":
        raw = gzip.decompress(raw)
    return raw.decode("utf-8-sig", errors="replace")


def _clean_html_text(raw: Any, max_len: int = 4500) -> str:
    if not raw:
        return ""
    s = _RE_HTML_BLOCK.sub("\n", str(raw))
    s = _RE_HTML_TAG.sub(" ", s)
    s = html.unescape(s).replace("\xa0", " ")
    lines = [" ".join(ln.split()) for ln in s.splitlines()]
    cleaned = "\n".join(ln for ln in lines if ln).strip()
    if len(cleaned) <= max_len:
        return cleaned
    cut = cleaned[: max_len - 3].rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{cut}..."


def fetch_drc_ebola_ocha(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    text = ""
    try:
        text = _decode_bytes(http_get(_DRC_OCHA_CSV_URL, DEFAULT_HTTP_TIMEOUT_SEC))
    except Exception as exc:
        logger.info("Primary OCHA DRC CSV failed (%s); falling back to HDX CKAN lookup", exc)

    header = text.splitlines()[0] if text.strip() else ""
    if "reference_date" not in header:
        pkg = json.loads(_decode_bytes(http_get(_DRC_OCHA_CKAN_URL, DEFAULT_HTTP_TIMEOUT_SEC)))
        resources = ((pkg.get("result") or {}).get("resources") or []) if isinstance(pkg, dict) else []
        candidates = [
            r for r in resources
            if isinstance(r, dict) and r.get("url")
            and str(r.get("url")).startswith(("https://", "http://"))
            and (str(r.get("format") or "").upper() == "CSV" or str(r.get("url")).lower().endswith(".csv"))
        ]
        candidates.sort(key=lambda r: (0 if "consolidated" in str(r.get("url") or "").lower() else 1))
        if not candidates:
            return _empty_df("drc_ebola_ocha")
        text = _decode_bytes(http_get(str(candidates[0]["url"]), DEFAULT_HTTP_TIMEOUT_SEC))

    dedup: Dict[Tuple[str, str, str, str, str, str], Dict[str, Any]] = {}
    for rec in csv.DictReader(io.StringIO(text)):
        tp = str(rec.get("time_period") or "").strip().lower()
        if tp and tp != "cumulative":
            continue
        dt = _iso_date_str(rec.get("reference_date"))
        measure = str(rec.get("measure") or "").strip().lower()
        val = _safe_float(rec.get("value"))
        if not dt or not measure or val is None:
            continue
        loc_level = str(rec.get("location_level") or "").strip()
        loc_code = str(rec.get("location_code") or "").strip()
        loc_name = str(rec.get("location_name") or "").strip()
        classification = str(rec.get("case_classification") or "").strip().lower()
        dedup[(loc_level, loc_code, loc_name, dt, measure, classification)] = {
            "location_level": loc_level,
            "location_code": loc_code,
            "location_name": loc_name,
            "date": dt,
            "measure": measure,
            "classification": classification,
            "value": val,
            "source": str(rec.get("source") or "INRB-UMIE").strip(),
        }
    if not dedup:
        return _empty_df("drc_ebola_ocha")
    return pl.DataFrame(list(dedup.values()), schema=FEED_SCHEMAS["drc_ebola_ocha"]).sort(
        ["location_level", "location_name", "measure", "classification", "date"],
        descending=[False, False, False, False, True],
    )


def fetch_who_don_drc(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    payload = json.loads(_decode_bytes(http_get(_WHO_DON_DRC_URL, DEFAULT_HTTP_TIMEOUT_SEC)))
    values = payload.get("value") if isinstance(payload, dict) else None
    if not isinstance(values, list):
        return _empty_df("who_don_drc")

    rows: List[Dict[str, Any]] = []
    for rec in values:
        if not isinstance(rec, dict):
            continue
        dt = _iso_date_str(rec.get("PublicationDate") or rec.get("PublicationDateAndTime"))
        title = _clean_html_text(rec.get("Title"), max_len=320)
        if not dt or not title:
            continue
        url_name = str(rec.get("UrlName") or "").strip()
        don_id = str(rec.get("DonId") or url_name).strip()
        item_url = (
            f"https://www.who.int/emergencies/disease-outbreak-news/item/{url_name}"
            if url_name
            else "https://www.who.int/emergencies/disease-outbreak-news"
        )
        rows.append({
            "don_id": don_id,
            "url_name": url_name,
            "title": title,
            "date": dt,
            "url": item_url,
            "overview": _clean_html_text(rec.get("Overview"), max_len=4500),
            "summary": _clean_html_text(rec.get("Summary"), max_len=4500),
            "epidemiology": _clean_html_text(rec.get("Epidemiology"), max_len=4500),
            "assessment": _clean_html_text(rec.get("Assessment"), max_len=4500),
            "response": _clean_html_text(rec.get("Response"), max_len=4500),
            "advice": _clean_html_text(rec.get("Advice"), max_len=2400),
        })
    if not rows:
        return _empty_df("who_don_drc")
    return pl.DataFrame(rows, schema=FEED_SCHEMAS["who_don_drc"]).sort(
        ["date", "don_id"], descending=[True, True]
    )


def _agg_delay_frame(df: pl.DataFrame, group_cols: List[str]) -> pl.DataFrame:
    return df.group_by(group_cols).agg([
        pl.col("as_of").max().alias("as_of"),
        pl.col("days").median().round(1).cast(pl.Float64).alias("median_days"),
        pl.col("days").quantile(0.75, interpolation="linear").round(1).cast(pl.Float64).alias("p75_days"),
        pl.col("days").quantile(0.90, interpolation="linear").round(1).cast(pl.Float64).alias("p90_days"),
        pl.len().cast(pl.Int64).alias("n_cases"),
    ])


def fetch_bdbv_delays(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    text = _decode_bytes(http_get(_BDBV_DELAYS_URL, DEFAULT_HTTP_TIMEOUT_SEC))
    rows: List[Dict[str, Any]] = []
    for rec in csv.DictReader(io.StringIO(text)):
        dt = _iso_date_str(rec.get("week_ending"))
        loc = str(rec.get("location_name") or "").strip()
        days = _safe_float(rec.get("days_sym_to_report"))
        if not dt or not loc or days is None or days < 0:
            continue
        rows.append({
            "location_name": loc,
            "date": dt,
            "as_of": _iso_date_str(rec.get("as_of")) or "",
            "days": days,
        })
    if not rows:
        return _empty_df("bdbv_delays")

    raw_df = pl.DataFrame(rows).filter(
        pl.col("as_of") == pl.col("as_of").max().over("location_name")
    )
    prov_df = raw_df.filter(pl.col("location_name") != "DRC")
    drc_upstream = raw_df.filter(pl.col("location_name") == "DRC")
    by_loc = _agg_delay_frame(prov_df, ["location_name", "date"]) if not prov_df.is_empty() else _empty_df("bdbv_delays")
    nat_src = drc_upstream if not drc_upstream.is_empty() else prov_df
    national = (
        _agg_delay_frame(nat_src, ["date"])
        .with_columns(pl.lit("DRC").alias("location_name"))
        .select(["location_name", "date", "as_of", "median_days", "p75_days", "p90_days", "n_cases"])
    )
    frames = [f.select(national.columns) for f in (national, by_loc) if not f.is_empty()]
    if not frames:
        return _empty_df("bdbv_delays")
    out = pl.concat(frames, how="vertical")
    return out.cast(FEED_SCHEMAS["bdbv_delays"]).sort(
        ["location_name", "date"], descending=[False, True]
    )


def _xmart_year_rows(http_get: Callable[[str, int], bytes], url: str, select: str, year_filter: str, order: str,
                     page: int, max_pages: int = 8) -> List[Any]:
    """Every row of a WHO xMart OData view matching `year_filter`, or an error; never a silent subset.

    xMart caps a response with $top and says nothing when rows are cut, so ask for the row count and page
    (in a stable `order`) until it is reached. Sorting is slow on this server, so the first page is unsorted
    and paging in order only happens when a filter's rows do not fit in one page.
    """
    label = url.rsplit("/", 1)[-1]

    def get(n: int, ordered: bool) -> Tuple[List[Any], Optional[int]]:
        q = {"$filter": year_filter, "$select": select, "$top": page, "$skip": n * page, "$count": "true"}
        if ordered:
            q["$orderby"] = order
        payload = json.loads(http_get(f"{url}?{urllib.parse.urlencode(q)}", 90).decode("utf-8"))
        batch = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(batch, list):
            raise RuntimeError(f"{label} ({year_filter}): not a result set")
        cnt = payload.get("@odata.count")
        return batch, cnt if isinstance(cnt, int) else None

    rows, total = get(0, ordered=False)
    if total is None and len(rows) >= page:
        raise RuntimeError(f"{label} ({year_filter}): a full page and no row count")
    if total is not None and len(rows) < total:  # more than one page: start over in a stable order
        rows = []
        for n in range(max_pages):
            batch, total = get(n, ordered=True)
            rows.extend(batch)
            if total is None or len(rows) >= total or len(batch) < page:
                break
        if total is not None and len(rows) < total:
            raise RuntimeError(f"{label} ({year_filter}): {len(rows)} of {total} rows")
    return rows


FLUNET_YEARS = 4  # ISO years of history before this one: enough for same-time-of-year comparisons across seasons
FLUNET_PAGE = 25000  # one ISO year of every country is ~12-14k rows


def fetch_who_flunet(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """Every country's FluNet reports since FLUNET_YEARS ago, one request per ISO year (deep $skip pages
    are slow on this server). A year that comes back short fails the whole fetch, leaving the previous
    cache in place instead of a partial table."""
    sel = (
        "ISO2,COUNTRY_CODE,COUNTRY_AREA_TERRITORY,WHOREGION,ISO_WEEKSTARTDATE,ORIGIN_SOURCE,"
        "SPEC_PROCESSED_NB,AH1N12009,AH3,ANOTSUBTYPED,INF_A,INF_B,INF_ALL,RSV,RSV_PROCESSED"
    )

    def year_rows(year: int) -> List[Any]:
        return _xmart_year_rows(http_get, "https://xmart-api-public.who.int/FLUMART/VIW_FNT", sel, f"ISO_YEAR eq {year}",
                                "ISO_WEEKSTARTDATE desc,COUNTRY_CODE,ORIGIN_SOURCE", FLUNET_PAGE)

    this_year = date.today().year
    years = list(range(this_year - FLUNET_YEARS, this_year + 1))
    values: List[Any] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for rows in pool.map(year_rows, years):
            values.extend(rows)
    if not values:
        return _empty_df("who_flunet")

    seen: set = set()
    unique: List[Dict[str, Any]] = []
    for rec in values:
        if not isinstance(rec, dict):
            continue
        ident = (rec.get("COUNTRY_CODE") or rec.get("ISO2"), rec.get("ISO_WEEKSTARTDATE"), rec.get("ORIGIN_SOURCE"))
        if ident in seen:  # a row that moved across a page boundary while we were paging
            continue
        seen.add(ident)
        unique.append(rec)
    values = unique

    # Aggregate multiple sentinel/nonsentinel sources within each country+week
    grouped: Dict[tuple[str, str], Dict[str, Any]] = {}
    field_map = {
        "SPEC_PROCESSED_NB": "spec_processed",
        "AH1N12009": "ah1n1pdm09",
        "AH3": "ah3n2",
        "ANOTSUBTYPED": "a_unsubtyped",
        "INF_A": "inf_a",
        "INF_B": "inf_b",
        "INF_ALL": "inf_all",
        "RSV": "rsv",
        "RSV_PROCESSED": "rsv_processed",
    }
    for rec in values:
        if not isinstance(rec, dict):
            continue
        loc_id = resolve_eu_location_id(rec.get("ISO2"), rec.get("COUNTRY_AREA_TERRITORY"))
        wk = _iso_date_str(rec.get("ISO_WEEKSTARTDATE"))
        if not loc_id or not wk:
            continue
        key = (loc_id, wk)
        cur = grouped.get(key)
        if cur is None:
            cur = {
                "location_id": loc_id,
                "country_name": str(rec.get("COUNTRY_AREA_TERRITORY") or loc_id).strip(),
                "who_region": str(rec.get("WHOREGION") or "").strip(),
                "week_start": wk,
                **{v: 0 for v in field_map.values()},
                "flu_pos_num": 0,
                "flu_pos_den": 0,
                "rsv_pos_num": 0,
                "rsv_pos_den": 0,
            }
            grouped[key] = cur
        for api_col, out_col in field_map.items():
            iv = _safe_int(rec.get(api_col))
            if iv is not None and iv > 0:
                cur[out_col] += iv
        # Each record is one source (sentinel, non-sentinel, ...) for this country-week. Only a record that
        # reports how many specimens it tested can contribute to positivity, and only if it is consistent.
        flu_den = _safe_int(rec.get("SPEC_PROCESSED_NB")) or 0
        flu_num = _safe_int(rec.get("INF_ALL"))
        if flu_num is None:
            flu_num = max(0, _safe_int(rec.get("INF_A")) or 0) + max(0, _safe_int(rec.get("INF_B")) or 0)
        if flu_den > 0 and 0 <= flu_num <= flu_den:
            cur["flu_pos_num"] += flu_num
            cur["flu_pos_den"] += flu_den
        rsv_den = _safe_int(rec.get("RSV_PROCESSED")) or 0
        rsv_num = _safe_int(rec.get("RSV")) or 0
        if rsv_den > 0 and 0 <= rsv_num <= rsv_den:
            cur["rsv_pos_num"] += rsv_num
            cur["rsv_pos_den"] += rsv_den

    if not grouped:
        return _empty_df("who_flunet")
    return pl.DataFrame(list(grouped.values()), schema=FEED_SCHEMAS["who_flunet"]).sort(
        ["location_id", "week_start"], descending=[False, True]
    )


FLUID_YEARS = 3  # ISO years of history before this one
FLUID_PAGE = 50000  # one ISO year of every country and age group is ~39k rows
_FLUID_FIELDS = {
    "ILI_CASE": "ili_case", "ILI_OUTPATIENTS": "ili_outpatients", "ILI_POP_COV": "ili_pop_cov",
    "ARI_CASE": "ari_case", "ARI_OUTPATIENTS": "ari_outpatients", "ARI_POP_COV": "ari_pop_cov",
    "SARI_CASE": "sari_case", "SARI_INPATIENTS": "sari_inpatients", "SARI_POP_COV": "sari_pop_cov", "SARI_DEATHS": "sari_deaths",
    "INTENSITY": "intensity", "TREND": "trend", "GEOSPREAD": "geospread", "IMPACT": "impact",
}
_QUALITATIVE = ("intensity", "trend", "geospread", "impact")


def _age_group(code: Any) -> Optional[str]:
    """FluID / RKI age codes -> "all", "unknown", "0-4", "65+" (leading zeros dropped)."""
    c = str(code or "").strip()
    u = c.upper()
    if u in ("ALL", "00+", "0+"):
        return "all"
    if u in ("UNKNOWN", "UNBEKANNT", ""):
        return "unknown"
    m = re.fullmatch(r"(\d+)\s*(?:TO|-)\s*(\d*)", u)
    if m:
        lo = str(int(m.group(1)))
        return f"{lo}-{int(m.group(2))}" if m.group(2) else f"{lo}+"
    m = re.fullmatch(r"(\d+)\+", u)
    if m:
        return f"{int(m.group(1))}+"
    return c.lower()


def fetch_who_fluid(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """WHO FluID epidemiological reports (ILI, ARI, SARI) for every country and age group, one request per year."""
    sel = "COUNTRY_CODE,COUNTRY_AREA_TERRITORY,WHOREGION,ISO_WEEKSTARTDATE,AGEGROUP_CODE," + ",".join(_FLUID_FIELDS)
    this_year = date.today().year

    def year_rows(year: int) -> List[Any]:
        return _xmart_year_rows(http_get, "https://xmart-api-public.who.int/FLUMART/VIW_FID_EPI", sel, f"ISO_YEAR eq {year}",
                                "ISO_WEEKSTARTDATE desc,COUNTRY_CODE,AGEGROUP_CODE", FLUID_PAGE)

    values: List[Any] = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for rows in pool.map(year_rows, range(this_year - FLUID_YEARS, this_year + 1)):
            values.extend(rows)
    out: List[Dict[str, Any]] = []
    for rec in values:
        if not isinstance(rec, dict):
            continue
        cc = str(rec.get("COUNTRY_CODE") or "").strip().upper()
        wk = _iso_date_str(rec.get("ISO_WEEKSTARTDATE"))
        if len(cc) != 3 or not wk:
            continue
        row: Dict[str, Any] = {
            "country_code": cc,
            "country_name": str(rec.get("COUNTRY_AREA_TERRITORY") or cc).strip(),
            "who_region": str(rec.get("WHOREGION") or "").strip(),
            "week_start": wk,
            "age_group": _age_group(rec.get("AGEGROUP_CODE")),
        }
        for api, col in _FLUID_FIELDS.items():
            v = _safe_int(rec.get(api))
            row[col] = None if v is None or v < 0 or (col in _QUALITATIVE and v == 0) else v  # 0 = "no information"
        out.append(row)
    if not out:
        return _empty_df("who_fluid")
    df = pl.DataFrame(out, schema=FEED_SCHEMAS["who_fluid"])
    # "All" and "ALL" both appear, sometimes for the same week: one row per country, week and age group,
    # taking each field from whichever report has it.
    keys = ["country_code", "week_start", "age_group"]
    df = df.group_by(keys, maintain_order=True).agg(
        [pl.col(c).drop_nulls().first() for c in FEED_SCHEMAS["who_fluid"] if c not in keys]
    ).select(list(FEED_SCHEMAS["who_fluid"]))
    return df.sort(["country_code", "week_start", "age_group"], descending=[False, True, False])


def fetch_who_dengue(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """WHO's validated global dengue table (the WHO dengue dashboard's data), every country and year."""
    url = "https://xmart-api-public.who.int/ARBOV/V_DENGUE_GLOBAL_VALIDATED_PUBLIC"
    sel = "ISO3,COUNTRY,WHO_REGION,START_DATE,DATE_TYPE,CASES,CONFIRMED_CASES,SEVERE_CASES,DEATHS,POPULATION"
    values = _xmart_year_rows(http_get, url, sel, "YEAR ge 1990", "ISO3,DATE_TYPE,START_DATE", 100000)
    today = date.today()
    best: Dict[tuple, Dict[str, Any]] = {}
    dropped_future = 0
    for rec in values:
        if not isinstance(rec, dict):
            continue
        cc = str(rec.get("ISO3") or "").strip().upper()
        start_s = _iso_date_str(rec.get("START_DATE"))
        kind = str(rec.get("DATE_TYPE") or "").strip().lower()
        cadence = "month" if kind == "month" else ("week" if kind in ("epiweek", "isoweek", "week") else None)
        if len(cc) != 3 or not start_s or cadence is None:
            continue
        start = date.fromisoformat(start_s)
        if start > today:  # the table holds some rows dated years ahead: data-entry errors, never "future data"
            dropped_future += 1
            continue
        if cadence == "week":
            end = start + timedelta(days=6)
        else:
            nxt = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
            end = nxt - timedelta(days=1)
        row = {
            "country_code": cc,
            "country_name": str(rec.get("COUNTRY") or cc).strip(),
            "who_region": str(rec.get("WHO_REGION") or "").strip(),
            "cadence": cadence,
            "period_start": start_s,
            "period_end": end.isoformat(),
            "cases": _safe_int(rec.get("CASES")),
            "confirmed_cases": _safe_int(rec.get("CONFIRMED_CASES")),
            "severe_cases": _safe_int(rec.get("SEVERE_CASES")),
            "deaths": _safe_int(rec.get("DEATHS")),
            "population": _safe_int(rec.get("POPULATION")),
        }
        key = (cc, cadence, start_s)
        cur = best.get(key)
        # A handful of periods appear twice; keep the fuller report.
        if cur is None or (row["cases"] or -1) > (cur["cases"] or -1):
            best[key] = row
    if dropped_future:
        logger.info("WHO dengue: dropped %d rows dated after today", dropped_future)
    if not best:
        return _empty_df("who_dengue")
    return pl.DataFrame(list(best.values()), schema=FEED_SCHEMAS["who_dengue"]).sort(
        ["country_code", "cadence", "period_start"], descending=[False, False, True]
    )


_RKI_RAW = "https://raw.githubusercontent.com/robert-koch-institut"
_RKI_FILES = (  # dataset, URL, value columns (cases, rate), week column, region id column
    ("flu_cases", f"{_RKI_RAW}/Influenzafaelle_in_Deutschland/main/IfSG_Influenzafaelle.tsv", "Fallzahl", "Inzidenz", "Meldewoche", "Region_Id"),
    ("rsv_cases", f"{_RKI_RAW}/Respiratorische_Synzytialvirusfaelle_in_Deutschland/main/IfSG_RSVfaelle.tsv", "Fallzahl", "Inzidenz",
     "Meldewoche", "Region_Id"),
    ("are_consultations", f"{_RKI_RAW}/ARE-Konsultationsinzidenz/main/ARE-Konsultationsinzidenz.tsv", None, "ARE_Konsultationsinzidenz",
     "Kalenderwoche", "Bundesland_ID"),
)


def fetch_rki_resp(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """RKI's open respiratory datasets (CC BY 4.0) for Germany and its states: notified flu and RSV, ARE consultations."""
    rows: List[Dict[str, Any]] = []
    for dataset, url, cases_col, rate_col, week_col, region_col in _RKI_FILES:
        text = http_get(url, 60).decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text), delimiter="\t")
        missing = {c for c in (cases_col, rate_col, week_col, region_col, "Altersgruppe") if c} - set(reader.fieldnames or [])
        if missing:
            raise RuntimeError(f"RKI {dataset}: columns {sorted(missing)} missing; the table layout changed")
        name_col = "Region" if "Region" in (reader.fieldnames or []) else "Bundesland"
        for rec in reader:
            m = re.fullmatch(r"(\d{4})-W(\d{2})", (rec.get(week_col) or "").strip())
            rid = (rec.get(region_col) or "").strip()
            if not m or not rid.isdigit():
                continue
            try:
                monday = date.fromisocalendar(int(m.group(1)), int(m.group(2)), 1)
            except ValueError:
                continue
            rows.append({
                "dataset": dataset,
                "region_id": rid.zfill(2),
                "region_name": (rec.get(name_col) or "").strip(),
                "age_group": _age_group(rec.get("Altersgruppe")),
                "week_start": monday.isoformat(),
                "cases": _safe_int(rec.get(cases_col)) if cases_col else None,
                "rate": _safe_float((rec.get(rate_col) or "").replace(",", ".")),
            })
    if not rows:
        return _empty_df("rki_resp")
    return pl.DataFrame(rows, schema=FEED_SCHEMAS["rki_resp"]).sort(
        ["dataset", "region_id", "age_group", "week_start"], descending=[False, False, False, True]
    )


NNDSS_YEARS = 2  # MMWR years of history before this one
NNDSS_PAGE = 50000


def _mmwr_week_start(year: int, week: int) -> date:
    """Sunday starting MMWR week `week` of `year` (week 1 is the first Sunday-start week with 4+ days in the year)."""
    jan4 = date(year, 1, 4)
    return jan4 - timedelta(days=(jan4.weekday() + 1) % 7) + timedelta(weeks=week - 1)


def fetch_cdc_nndss(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """NNDSS weekly table: every condition's current-week count by reporting area, as CSV pages.

    Regions (New England, ...) are left out (they are sums of states); conditions not reportable in an
    area ("N") or unavailable ("U") have no row. The row count is checked, so a short read fails."""
    base = "https://data.cdc.gov/resource/x9gk-5huc"
    this_year = date.today().year
    where = (f"year >= '{this_year - NNDSS_YEARS}' and (location1 is not null or states = 'U.S. Residents') "
             "and (m1_flag is null or m1_flag = '-')")
    head = json.loads(http_get(f"{base}.json?{urllib.parse.urlencode({'$select': 'count(*) as n', '$where': where})}", 60))
    total = int(float(head[0]["n"]))
    pages = -(-total // NNDSS_PAGE)

    def page(i: int) -> pl.DataFrame:
        q = {"$select": "states,year,week,label,m1,m1_flag", "$where": where, "$order": ":id", "$limit": NNDSS_PAGE,
             "$offset": i * NNDSS_PAGE}
        raw = http_get(f"{base}.csv?{urllib.parse.urlencode(q)}", 120)
        return pl.read_csv(io.BytesIO(raw), infer_schema=False)

    with ThreadPoolExecutor(max_workers=3) as pool:
        frames = list(pool.map(page, range(pages)))
    df = pl.concat(frames) if frames else pl.DataFrame()
    if df.height < total:
        raise RuntimeError(f"NNDSS: {df.height} of {total} rows")
    if df.height == 0:
        return _empty_df("cdc_nndss")
    missing = {"states", "year", "week", "label", "m1", "m1_flag"} - set(df.columns)
    if missing:
        raise RuntimeError(f"NNDSS: columns {sorted(missing)} missing")
    weeks = df.select(pl.col("year").cast(pl.Int64, strict=False).alias("y"), pl.col("week").cast(pl.Int64, strict=False).alias("w")).unique().drop_nulls()
    starts = {(y, w): _mmwr_week_start(y, w).isoformat() for y, w in weeks.iter_rows() if 1 <= w <= 53}
    lut = pl.DataFrame({"y": [k[0] for k in starts], "w": [k[1] for k in starts], "week_start": list(starts.values())},
                       schema={"y": pl.Int64, "w": pl.Int64, "week_start": pl.Utf8})
    out = (
        df.with_columns(pl.col("year").cast(pl.Int64, strict=False).alias("y"), pl.col("week").cast(pl.Int64, strict=False).alias("w"))
        .join(lut, on=["y", "w"], how="inner")
        .select(
            pl.col("states").str.strip_chars().alias("location"),
            pl.col("label").str.strip_chars().alias("label"),
            "week_start",
            pl.when(pl.col("m1").is_not_null() & (pl.col("m1") != "")).then(pl.col("m1").cast(pl.Float64, strict=False))
            .when(pl.col("m1_flag") == "-").then(pl.lit(0.0)).otherwise(None).round(0).cast(pl.Int64).alias("cases"),
        )
        .filter(pl.col("cases").is_not_null())
    )
    # The table occasionally repeats a row (republished week); keep the larger count.
    out = out.group_by(["location", "label", "week_start"]).agg(pl.col("cases").max())
    return out.select(list(FEED_SCHEMAS["cdc_nndss"])).sort(["label", "location", "week_start"], descending=[False, False, True])


_XLSX_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main",
            "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
            "rel": "http://schemas.openxmlformats.org/package/2006/relationships"}


def _xlsx_sheet_rows(data: bytes, sheet_name: str) -> List[List[Optional[str]]]:
    """Cell text of one worksheet of an .xlsx file, row by row (standard library only, no styles or formulas)."""
    z = zipfile.ZipFile(io.BytesIO(data))
    m = _XLSX_NS["m"]
    shared: List[str] = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", _XLSX_NS):
            shared.append("".join(t.text or "" for t in si.iter(f"{{{m}}}t")))
    wb = ET.fromstring(z.read("xl/workbook.xml"))
    rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).findall("rel:Relationship", _XLSX_NS)}
    target = None
    for sh in wb.find("m:sheets", _XLSX_NS):
        if (sh.get("name") or "").strip().lower() == sheet_name.lower():
            target = rels.get(sh.get(f"{{{_XLSX_NS['r']}}}id"))
    if not target:
        raise RuntimeError(f"xlsx: no sheet {sheet_name!r}")
    path = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
    rows: List[List[Optional[str]]] = []
    for r in ET.fromstring(z.read(path)).find("m:sheetData", _XLSX_NS):
        cells: Dict[int, Optional[str]] = {}
        for c in r:
            ref = c.get("r") or ""
            letters = "".join(ch for ch in ref if ch.isalpha())
            col = 0
            for ch in letters:
                col = col * 26 + (ord(ch.upper()) - 64)
            t = c.get("t")
            v = c.find("m:v", _XLSX_NS)
            if t == "inlineStr":
                text = "".join(x.text or "" for x in c.iter(f"{{{m}}}t"))
            elif v is None:
                text = None
            elif t == "s":
                text = shared[int(v.text)]
            else:
                text = v.text
            cells[col - 1] = text
        rows.append([cells.get(i) for i in range(max(cells) + 1)] if cells else [])
    return rows


_MEASLES_COLS = {
    "measles suspect": "measles_suspected", "measles clinical": "measles_clinical", "measles epi-linked": "measles_epi_linked",
    "measles lab-confirmed": "measles_lab_confirmed", "measles total": "measles_total", "rubella clinical": "rubella_clinical",
    "rubella epi-linked": "rubella_epi_linked", "rubella lab-confirmed": "rubella_lab_confirmed", "rubella total": "rubella_total",
    "discarded": "discarded",
}


def fetch_who_measles(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """WHO's provisional monthly measles and rubella workbook (sheet "WEB"), every country since 2012."""
    rows = _xlsx_sheet_rows(http_get(FEED_SPECS["who_measles"]["source_url"], 90), "WEB")
    if not rows:
        return _empty_df("who_measles")
    header = [re.sub(r"\s+", " ", (h or "")).strip().lower() for h in rows[0]]
    need = {"country", "iso3", "year", "month", *_MEASLES_COLS}
    if need - set(header):
        raise RuntimeError(f"WHO measles: columns {sorted(need - set(header))} missing; the workbook layout changed")
    ix = {h: i for i, h in enumerate(header)}

    def cell(row: List[Optional[str]], name: str) -> Optional[str]:
        i = ix[name]
        return row[i] if i < len(row) else None

    out: List[Dict[str, Any]] = []
    for row in rows[1:]:
        cc = str(cell(row, "iso3") or "").strip().upper()
        y, mo = _safe_int(cell(row, "year")), _safe_int(cell(row, "month"))
        if len(cc) != 3 or not y or not mo or not 1 <= mo <= 12:
            continue
        rec: Dict[str, Any] = {"country_code": cc, "country_name": str(cell(row, "country") or cc).strip(),
                               "who_region": str(cell(row, "region") or "").strip() if "region" in ix else "",
                               "month_start": date(y, mo, 1).isoformat()}
        for src, col in _MEASLES_COLS.items():
            v = _safe_int(cell(row, src))
            rec[col] = v if v is None or v >= 0 else None
        out.append(rec)
    if not out:
        return _empty_df("who_measles")
    df = pl.DataFrame(out, schema=FEED_SCHEMAS["who_measles"])
    today = date.today().replace(day=1).isoformat()
    return df.filter(pl.col("month_start") <= today).unique(["country_code", "month_start"], keep="last").sort(
        ["country_code", "month_start"], descending=[False, True])


INFODENGUE_MIN_POP = 100_000  # cities at or above this population (~340, all state capitals, ~58% of Brazil)
INFODENGUE_YEARS = 2  # epidemiological years before this one
INFODENGUE_DISEASES = ("dengue", "chikungunya")
INFODENGUE_MAX_FAILED = 0.02  # share of city requests that may fail before the fetch as a whole fails


def fetch_infodengue_br(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """InfoDengue city reports for Brazil's larger cities, from IBGE's latest population estimates.

    InfoDengue serves one city per request, so all 5,570 municipalities would be ~11,000 requests a day;
    this takes the cities over INFODENGUE_MIN_POP instead."""
    ibge = json.loads(http_get("https://apisidra.ibge.gov.br/values/t/6579/n6/all/v/all/p/last%201", 60))
    cities = []
    for r in ibge[1:] if isinstance(ibge, list) else []:
        v, code, name = str(r.get("V") or ""), str(r.get("D1C") or ""), str(r.get("D1N") or "")
        if v.isdigit() and int(v) >= INFODENGUE_MIN_POP and len(code) == 7:
            city, _, uf = name.rpartition(" - ")
            cities.append((code, city.strip() or name, uf.strip()))
    if not cities:
        raise RuntimeError(f"IBGE city list: no cities over {INFODENGUE_MIN_POP}")
    this_year = date.today().year
    jobs = [(c, d) for c in cities for d in INFODENGUE_DISEASES]

    def one(job: Tuple[Tuple[str, str, str], str]) -> Optional[List[Dict[str, Any]]]:
        (code, city, uf), disease = job
        q = {"geocode": code, "disease": disease, "format": "csv", "ew_start": 1, "ew_end": 53,
             "ey_start": this_year - INFODENGUE_YEARS, "ey_end": this_year}
        url = f"https://info.dengue.mat.br/api/alertcity?{urllib.parse.urlencode(q)}"
        for attempt in range(2):
            try:
                text = http_get(url, 60).decode("utf-8")
                break
            except Exception as exc:  # noqa: BLE001 - one city's failure is counted, not fatal
                if attempt:
                    logger.warning("InfoDengue %s %s failed: %s", code, disease, exc)
                    return None
        out = []
        for rec in csv.DictReader(io.StringIO(text)):
            wk = _iso_date_str(rec.get("data_iniSE"))
            if not wk:
                continue
            out.append({
                "geocode": code, "city": (rec.get("municipio_nome") or city).strip(), "uf": uf, "disease": disease, "week_start": wk,
                "cases": _safe_int(rec.get("casos")), "cases_est": _safe_float(rec.get("casos_est")),
                "cases_est_min": _safe_float(rec.get("casos_est_min")), "cases_est_max": _safe_float(rec.get("casos_est_max")),
                "rt": _safe_float(rec.get("Rt")), "alert_level": _safe_int(rec.get("nivel")), "population": _safe_int(rec.get("pop")),
            })
        return out

    rows: List[Dict[str, Any]] = []
    failed = 0
    with ThreadPoolExecutor(max_workers=6) as pool:
        for res in pool.map(one, jobs):
            if res is None:
                failed += 1
            else:
                rows.extend(res)
    if failed > INFODENGUE_MAX_FAILED * len(jobs):
        raise RuntimeError(f"InfoDengue: {failed} of {len(jobs)} city requests failed")
    if not rows:
        return _empty_df("infodengue_br")
    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["infodengue_br"])
    return df.unique(["geocode", "disease", "week_start"], keep="first").sort(
        ["disease", "geocode", "week_start"], descending=[False, False, True])


def _socrata_all(http_get: Callable[[str, int], bytes], dataset: str, select: str, where: str, page: int = 50000,
                 workers: int = 3) -> pl.DataFrame:
    """Every row of a data.cdc.gov query as strings, in pages, checked against the row count."""
    base = f"https://data.cdc.gov/resource/{dataset}"
    head = json.loads(http_get(f"{base}.json?{urllib.parse.urlencode({'$select': 'count(*) as n', '$where': where})}", 60))
    total = int(float(head[0]["n"]))

    def one(i: int) -> pl.DataFrame:
        q = {"$select": select, "$where": where, "$order": ":id", "$limit": page, "$offset": i * page}
        return pl.read_csv(io.BytesIO(http_get(f"{base}.csv?{urllib.parse.urlencode(q)}", 120)), infer_schema=False)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        frames = [f for f in pool.map(one, range(-(-total // page))) if f.height]
    df = pl.concat(frames, how="diagonal") if frames else pl.DataFrame()
    if df.height < total:
        raise RuntimeError(f"{dataset}: {df.height} of {total} rows")
    return df


_HRD_AGES = {"ped0to4": "0-4", "ped5to17": "5-17", "adult18to49": "18-49", "adult50to64": "50-64", "adult65to74": "65-74",
             "adult75plus": "75+", "unk": "unknown"}
_HRD_PATHOGENS = {"c19": "covid19", "flu": "flu", "rsv": "rsv"}


def fetch_cdc_nhsn_hrd(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """NHSN Hospital Respiratory Data: every week since reporting resumed, every jurisdiction, long format."""
    cols: Dict[str, Tuple[str, str, str]] = {}
    for code, pid in _HRD_PATHOGENS.items():
        cols[f"totalconf{code}newadm"] = (pid, "admissions", "all")
        for suffix, age in _HRD_AGES.items():
            cols[f"numconf{code}newadm{suffix}"] = (pid, "admissions", age)
        cols[f"totalconf{code}hosppats"] = (pid, "patients", "all")
        cols[f"totalconf{code}icupats"] = (pid, "icu_patients", "all")
        cols[f"pctconf{code}inptbeds"] = (pid, "bed_share", "all")
    df = _socrata_all(http_get, "ua7e-t2fy", ",".join(["weekendingdate", "jurisdiction", *cols]), "weekendingdate is not null")
    present = [c for c in cols if c in df.columns]
    if not present or "jurisdiction" not in df.columns:
        raise RuntimeError("NHSN HRD: expected columns missing; the table layout changed")
    long = df.select(
        pl.col("jurisdiction").str.strip_chars().alias("location"),
        pl.col("weekendingdate").str.slice(0, 10).alias("week_end"),
        *[pl.col(c) for c in present],
    ).unpivot(index=["location", "week_end"], on=present, variable_name="col", value_name="raw")
    lut = pl.DataFrame({"col": present, "pathogen": [cols[c][0] for c in present], "metric": [cols[c][1] for c in present],
                        "age": [cols[c][2] for c in present]})
    out = (long.join(lut, on="col").with_columns(pl.col("raw").cast(pl.Float64, strict=False).alias("value"))
           .filter(pl.col("value").is_not_null() & (pl.col("value") >= 0)))
    return out.select(list(FEED_SCHEMAS["cdc_nhsn_hrd"])).sort(["pathogen", "metric", "location", "week_end"])


def _respnet_age(a: str) -> Optional[str]:
    """RESP-NET's age labels ("0-<1 yr", "65+ yr", "Adults") as "<1", "65+", "18+"; None for anything unknown."""
    a = (a or "").strip().lower().replace("≥", "").replace(" years", "").replace(" yr", "").replace(" (children)", "")
    named = {"overall": "all", "adults": "18+", "pediatrics": "0-17", "0-<1": "<1"}
    if a in named:
        return named[a]
    m = re.fullmatch(r"(\d+)-(\d+)", a) or re.fullmatch(r"(\d+)\+", a)
    return a if m else None


def fetch_cdc_respnet(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """RESP-NET weekly hospitalization rates, all races and sexes, every network, catchment and age group."""
    where = "date_type = 'Week Ending Date' and data_type = 'Weekly Rate' and race = 'All' and sex = 'All'"
    df = _socrata_all(http_get, "kvib-3txy", "surveillance_network,state,date,age_category,rate_type,estimate", where)
    if df.height == 0:
        return _empty_df("cdc_respnet")
    ages = {a: _respnet_age(a) for a in df["age_category"].unique().to_list() if a}
    out = df.select(
        pl.col("surveillance_network").alias("network"),
        pl.col("state").alias("location"),
        pl.col("date").str.slice(0, 10).alias("week_end"),
        pl.col("age_category").replace_strict(ages, default=None, return_dtype=pl.Utf8).alias("age"),
        pl.col("rate_type").str.to_lowercase().str.replace("-", "_", literal=True).alias("rate_type"),
        pl.col("estimate").cast(pl.Float64, strict=False).alias("rate"),
    ).filter(pl.col("age").is_not_null() & pl.col("rate").is_not_null() & pl.col("rate_type").is_in(["observed", "age_adjusted"]))
    return out.unique(["network", "location", "week_end", "age", "rate_type"], keep="first").sort(
        ["network", "location", "age", "week_end"])


WW_TARGETED_YEARS = 2
_WW_TARGETED = (  # dataset, pathogen, {pcr_target: strata} (a target not listed is left out)
    ("akvg-8vrb", "measles", {"mev_wt": ""}),
    ("mtpu-urpp", "flu.a.h5", {"fluav a h5": ""}),
    ("xpxn-rzgz", "mpox", {"hmpxv": "", "hmpxv clade i": "clade=i", "hmpxv clade ii": "clade=ii"}),
)


def fetch_cdc_ww_targeted(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """CDC's targeted wastewater tests as the weekly share of sampling sites with a detection, by state and nationally."""
    since = (date.today() - timedelta(days=365 * WW_TARGETED_YEARS)).isoformat()
    frames = []
    for dataset, pid, targets in _WW_TARGETED:
        df = _socrata_all(http_get, dataset, "state_territory,site,sample_collect_date,pcr_target,pcr_target_detect",
                          f"sample_collect_date >= '{since}'")
        if df.height == 0:
            continue
        d = (df.with_columns(pl.col("pcr_target").str.strip_chars().str.to_lowercase().alias("t"))
             .filter(pl.col("t").is_in(list(targets)) & pl.col("pcr_target_detect").str.to_lowercase().is_in(["yes", "no"]))
             .with_columns(pl.col("t").replace_strict(targets, return_dtype=pl.Utf8).alias("strata"),
                           pl.col("state_territory").str.strip_chars().str.to_uppercase().alias("location"),
                           (pl.col("pcr_target_detect").str.to_lowercase() == "yes").alias("hit"),
                           pl.col("sample_collect_date").str.slice(0, 10).str.to_date(strict=False).alias("d"))
             .filter(pl.col("d").is_not_null()))
        # MMWR week: Sunday start
        d = d.with_columns((pl.col("d") - pl.duration(days=pl.col("d").dt.weekday() % 7)).alias("ws"))
        site_week = d.group_by(["strata", "location", "site", "ws"]).agg(pl.col("hit").any())
        by_state = site_week.group_by(["strata", "location", "ws"]).agg(pl.len().alias("sites"), pl.col("hit").sum().alias("sites_detected"))
        nation = site_week.group_by(["strata", "ws"]).agg(pl.len().alias("sites"), pl.col("hit").sum().alias("sites_detected")).with_columns(
            pl.lit("US").alias("location"))
        frames.append(pl.concat([by_state, nation.select(by_state.columns)]).with_columns(pl.lit(pid).alias("pathogen")))
    if not frames:
        return _empty_df("cdc_ww_targeted")
    out = pl.concat(frames).select(
        "pathogen", "strata", "location", pl.col("ws").cast(pl.Utf8).alias("week_start"),
        pl.col("sites").cast(pl.Int64), pl.col("sites_detected").cast(pl.Int64))
    return out.sort(["pathogen", "strata", "location", "week_start"])


# WHO GHO indicator code -> (pathogen id, indicator id, strata). Chosen for coverage and currency (data to 2023+);
# series that stopped years ago (cholera, meningitis) or that GHO serves empty (WHS3_522) are left out. GHO's TB
# incidence leaves out India, which publishes its own estimates.
GHO_INDICATORS: Dict[str, Tuple[str, str, str]] = {
    "WHS3_62": ("measles", "cases", ""), "WHS3_57": ("rubella", "cases", ""), "WHS3_55": ("rubella", "cases", "form=congenital"),
    "WHS3_53": ("mumps", "cases", ""), "WHS3_43": ("pertussis", "cases", ""), "WHS3_41": ("diphtheria", "cases", ""),
    "WHS3_46": ("tetanus", "cases", ""), "WHS3_56": ("tetanus", "cases", "form=neonatal"), "WHS3_49": ("polio", "cases", ""),
    "WHS3_50": ("yellow_fever", "cases", ""), "WHS3_42": ("japanese_encephalitis", "cases", ""),
    "TB_e_inc_num": ("tuberculosis", "cases", "method=estimate"), "TB_e_mort_exc_tbhiv_num": ("tuberculosis", "deaths", "method=estimate;hiv=negative"),
    "WHS3_45": ("leprosy", "cases", ""), "NTD_YAWSNUM": ("yaws", "cases", ""),
    "NTD_1": ("buruli_ulcer", "cases", ""), "NTD_4": ("trypanosomiasis", "cases", "subspecies=gambiense"),
    "NTD_5": ("trypanosomiasis", "cases", "subspecies=rhodesiense"), "NTD_LEISHCNUM": ("leishmaniasis", "cases", "form=cutaneous"),
    "CaseCS": ("syphilis", "cases", "form=congenital"), "MALARIA_CONF_CASES": ("malaria", "cases", "case_status=confirmed"),
    "MDG_0000000020": ("tuberculosis", "case_rate", "method=estimate"), "MALARIA_EST_CASES": ("malaria", "cases", "method=estimate"),
    "MALARIA_EST_DEATHS": ("malaria", "deaths", "method=estimate"), "HIV_0000000026": ("hiv", "cases", "method=estimate"),
    "NTD_RAB2": ("rabies", "deaths", ""),
    "WHS4_100": ("pertussis", "vaccination_coverage", "vaccine=dtp3"), "WHS8_110": ("measles", "vaccination_coverage", "vaccine=mcv1"),
    "MCV2": ("measles", "vaccination_coverage", "vaccine=mcv2"), "WHS4_117": ("hepatitis.b", "vaccination_coverage", "vaccine=hepb3"),
    "WHS4_129": ("haemophilus", "vaccination_coverage", "vaccine=hib3"), "PCV3": ("pneumococcus", "vaccination_coverage", "vaccine=pcv3"),
    "ROTAC": ("rotavirus", "vaccination_coverage", "vaccine=rotac"), "WHS4_543": ("tuberculosis", "vaccination_coverage", "vaccine=bcg"),
    "VACCINECOVERAGE_YFV": ("yellow_fever", "vaccination_coverage", "vaccine=yfv"),
    "WHS4_544": ("polio", "vaccination_coverage", "vaccine=ipv"),
    "SDGHPVRECEIVED": ("hpv", "vaccination_coverage", "vaccine=hpv;age=9-14;sex=female"),
}


def fetch_who_gho(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """The GHO indicators in GHO_INDICATORS, country values only (sex-disaggregated rows left out)."""

    def one(code: str) -> List[Dict[str, Any]]:
        q = urllib.parse.urlencode({"$filter": "SpatialDimType eq 'COUNTRY'"})
        payload = json.loads(http_get(f"https://ghoapi.azureedge.net/api/{code}?{q}", 90))
        rows = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            raise RuntimeError(f"GHO {code}: not a result set")
        out = []
        for r in rows:
            if r.get("SpatialDimType") != "COUNTRY" or r.get("Dim1") not in (None, "", "SEX_BTSX", "BTSX") or r.get("Dim2") not in (None, ""):
                continue
            cc, yr, v = str(r.get("SpatialDim") or "").upper(), _safe_int(r.get("TimeDim")), _safe_float(r.get("NumericValue"))
            if len(cc) == 3 and yr and v is not None:
                out.append({"code": code, "country_code": cc, "year": yr, "value": v,
                            "low": _safe_float(r.get("Low")), "high": _safe_float(r.get("High"))})
        return out

    rows: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for part in pool.map(one, list(GHO_INDICATORS)):
            rows.extend(part)
    if not rows:
        return _empty_df("who_gho")
    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["who_gho"])
    return df.unique(["code", "country_code", "year"], keep="first").sort(["code", "country_code", "year"])


def fetch_phac_rvdss(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """PHAC's RVDSS weekly table (FluWatch+): tests and detections by virus and province, current season."""
    df = pl.read_csv(io.BytesIO(http_get(FEED_SPECS["phac_rvdss"]["source_url"], 60)), infer_schema=False)
    need = {"region", "province", "date", "virus", "tests", "detections"}
    if need - set(df.columns):
        raise RuntimeError(f"RVDSS: columns {sorted(need - set(df.columns))} missing; the table layout changed")
    out = df.select(
        pl.col("region").str.strip_chars(), pl.col("province").str.strip_chars(),
        pl.col("date").str.slice(0, 10).alias("week_end"), pl.col("virus").str.strip_chars(),
        pl.col("tests").cast(pl.Float64, strict=False).cast(pl.Int64).alias("tests"),
        pl.col("detections").cast(pl.Float64, strict=False).cast(pl.Int64).alias("detections"),
    ).filter(pl.col("tests").is_not_null() | pl.col("detections").is_not_null())
    return out.sort(["province", "virus", "week_end"])


def fetch_who_covid(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """WHO's weekly COVID-19 table: new cases and deaths per country and reporting week."""
    df = pl.read_csv(io.BytesIO(http_get(FEED_SPECS["who_covid"]["source_url"], 120)), infer_schema=False)
    df = df.rename({c: c.lstrip("﻿").strip() for c in df.columns})
    need = {"Date_reported", "Country_code", "New_cases", "New_deaths"}
    if need - set(df.columns):
        raise RuntimeError(f"WHO COVID-19: columns {sorted(need - set(df.columns))} missing; the table layout changed")
    out = df.select(
        pl.col("Country_code").str.strip_chars().alias("country_code"),
        pl.col("Date_reported").str.slice(0, 10).alias("week_end"),
        pl.col("New_cases").cast(pl.Float64, strict=False).cast(pl.Int64).alias("cases"),
        pl.col("New_deaths").cast(pl.Float64, strict=False).cast(pl.Int64).alias("deaths"),
    ).filter((pl.col("country_code").str.len_chars() == 2) & (pl.col("cases").is_not_null() | pl.col("deaths").is_not_null()))
    return out.unique(["country_code", "week_end"], keep="last").sort(["country_code", "week_end"])


_NCHS_CAUSES = {"covid_19_deaths": "covid19", "influenza_deaths": "influenza", "pneumonia_deaths": "pneumonia",
                "pneumonia_influenza_or_covid_19_deaths": "pic", "total_deaths": "all"}


def fetch_nchs_deaths(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """NCHS provisional weekly deaths by cause and state (2020 on), long format."""
    df = _socrata_all(http_get, "r8kw-7aab", ",".join(["data_as_of", "week_ending_date", "state", *_NCHS_CAUSES]),
                      "`group` = 'By Week'")
    present = [c for c in _NCHS_CAUSES if c in df.columns]
    if not present or "state" not in df.columns:
        raise RuntimeError("NCHS deaths: expected columns missing; the table layout changed")
    long = df.select(
        pl.col("state").str.strip_chars(), pl.col("week_ending_date").str.slice(0, 10).alias("week_end"),
        pl.col("data_as_of").str.slice(0, 10).alias("as_of"), *present,
    ).unpivot(index=["state", "week_end", "as_of"], on=present, variable_name="col", value_name="raw")
    out = long.with_columns(
        pl.col("col").replace_strict(_NCHS_CAUSES, return_dtype=pl.Utf8).alias("cause"),
        pl.col("raw").cast(pl.Float64, strict=False).cast(pl.Int64).alias("deaths"),
    ).filter(pl.col("deaths").is_not_null())
    return out.select(list(FEED_SCHEMAS["nchs_deaths"])).sort(["cause", "state", "week_end"])


SENTINELLES_INDICATORS = {3: "ILI", 6: "chickenpox", 7: "acute diarrhoea", 25: "ARI"}
SENTINELLES_RETRY_SEC = 20.0  # when a 429 names no reset time; sentiweb allows 15 requests per 10 minutes, a refresh uses 8


def fetch_sentinelles_fr(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """Sentinelles weekly incidence, national and by (pre-2016) region, for each indicator in SENTINELLES_INDICATORS."""
    frames = []
    for ind in SENTINELLES_INDICATORS:
        for geo in ("PAY", "REG"):
            url = f"https://www.sentiweb.fr/datasets/all/inc-{ind}-{geo}.csv"
            try:
                raw = http_get(url, 90).decode("utf-8", "replace")
            except urllib.error.HTTPError as exc:  # sentiweb rate-limits bursts: wait once, then let a second 429 fail
                if exc.code != 429:
                    raise
                hdrs = exc.headers or {}
                wait = _safe_float(hdrs.get("X-RateLimit-Reset") or hdrs.get("Retry-After")) or SENTINELLES_RETRY_SEC
                time.sleep(min(max(wait, 1.0), 60.0) + 1.0)
                raw = http_get(url, 90).decode("utf-8", "replace")
            body = "\n".join(line for line in raw.splitlines() if not line.startswith("#"))
            d = pl.read_csv(io.StringIO(body), infer_schema=False)
            need = {"week", "inc", "inc_low", "inc_up", "inc100", "inc100_low", "inc100_up", "geo_insee", "geo_name"}
            if need - set(d.columns):
                raise RuntimeError(f"Sentinelles {ind}/{geo}: columns {sorted(need - set(d.columns))} missing; the layout changed")
            frames.append(d.with_columns(pl.lit(ind).alias("indicator"), pl.lit(geo).alias("_level")))
    df = pl.concat(frames, how="diagonal")
    wk = pl.col("week").str.strip_chars()
    out = df.select(
        pl.col("indicator").cast(pl.Int64),
        pl.when(pl.col("_level") == "PAY").then(pl.lit("FR")).otherwise(pl.col("geo_insee").str.strip_chars()).alias("geo"),
        pl.col("geo_name").str.strip_chars(),
        pl.date(wk.str.slice(0, 4).cast(pl.Int32, strict=False), 1, 4).alias("_jan4"),
        wk.str.slice(4, 2).cast(pl.Int32, strict=False).alias("_wk"),
        *[pl.col(a).cast(pl.Float64, strict=False).cast(pl.Int64).alias(b)
          for a, b in (("inc", "cases"), ("inc_low", "cases_low"), ("inc_up", "cases_high"))],
        *[pl.col(a).cast(pl.Float64, strict=False).alias(b)
          for a, b in (("inc100", "rate"), ("inc100_low", "rate_low"), ("inc100_up", "rate_high"))],
    ).filter(pl.col("_jan4").is_not_null() & pl.col("_wk").is_not_null() & pl.col("rate").is_not_null())
    # ISO week N starts on the Monday of the week holding 4 January, plus N-1 weeks
    monday = pl.col("_jan4") - pl.duration(days=pl.col("_jan4").dt.weekday() - 1) + pl.duration(weeks=pl.col("_wk") - 1)
    out = out.with_columns(monday.cast(pl.Utf8).alias("week_start")).select(list(FEED_SCHEMAS["sentinelles_fr"]))
    return out.unique(["indicator", "geo", "week_start"], keep="last").sort(["indicator", "geo", "week_start"])


# FOPH dataset -> pathogen id. Names are FOPH's export ids (https://www.idd.bag.admin.ch, "Data" pages).
FOPH_DATASETS: Dict[str, str] = {
    "INFLUENZA_oblig": "flu", "COVID19_oblig": "covid19", "MEASLES_oblig": "measles", "CAMPYLOBACTERIOSIS_oblig": "campylobacteriosis",
    "SALMONELLOSIS_oblig": "salmonella", "SHIGELLOSIS_oblig": "shigellosis", "EHEC_oblig": "stec", "LISTERIOSIS_oblig": "listeriosis",
    "HEPATITIS_A_oblig": "hepatitis.a", "HEPATITIS_B_oblig": "hepatitis.b", "HEPATITIS_C_oblig": "hepatitis.c",
    "HEPATITIS_E_oblig": "hepatitis.e", "HIV_oblig": "hiv", "SYPHILIS_oblig": "syphilis", "GONORRHEA_oblig": "gonorrhea",
    "CHLAMYDIOSIS_oblig": "chlamydia", "TBE_oblig": "tbe", "TULAREMIA_oblig": "tularemia", "LEGIONELLOSIS_oblig": "legionellosis",
    "INFLUENZA_sentinella": "resp.ili", "LYME_sentinella": "lyme",
}
FOPH_MAX_FAILED = 2  # datasets that may fail before the refresh counts as broken


def _foph_period_start(temporal: pl.Expr, cadence: pl.Expr) -> pl.Expr:
    """"2026-W49" -> that ISO week's Monday; "2026-M10" -> 2026-10-01."""
    year = temporal.str.slice(0, 4).cast(pl.Int32, strict=False)
    num = temporal.str.slice(6).cast(pl.Int32, strict=False)
    jan4 = pl.date(year, 1, 4)
    monday = jan4 - pl.duration(days=jan4.dt.weekday() - 1) + pl.duration(weeks=num - 1)
    return pl.when(cadence == "week").then(monday).otherwise(pl.date(year, num, 1))


def fetch_foph_ch(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """FOPH IDD exports: weekly where FOPH publishes weeks, else monthly; all sexes; country, canton and Sentinella regions."""

    def one(name: str) -> Optional[pl.DataFrame]:
        try:
            d = pl.read_csv(io.BytesIO(http_get(f"{FEED_SPECS['foph_ch']['source_url']}{name}/csv", 120)), infer_schema=False)
        except Exception as exc:  # one missing export should not sink the rest
            logger.warning("FOPH %s: %s", name, exc)
            return None
        need = {"valueCategory", "temporal", "temporal_type", "georegion", "georegion_type", "value"}
        if need - set(d.columns):
            raise RuntimeError(f"FOPH {name}: columns {sorted(need - set(d.columns))} missing; the export layout changed")
        for col, default in (("agegroup", "all"), ("sex", "all"), ("type", "all"), ("incValue", None), ("prctConsultations", None),
                             ("dataComplete", None)):
            if col not in d.columns:
                d = d.with_columns(pl.lit(default, dtype=pl.Utf8).alias(col))
        d = d.with_columns(pl.col("temporal_type").replace({"iso_week": "week"}).alias("cadence")).filter(
            pl.col("valueCategory").is_in(["cases", "consultations"]) & pl.col("cadence").is_in(["week", "month"])
            & (pl.col("sex") == "all") & pl.col("georegion_type").is_in(["country", "CHFL", "canton", "sentinella_region"])
            & (pl.col("georegion") != "unknown"))
        if name == "LYME_sentinella":  # its "consultations" are for tick bites; Lyme disease itself is "cases"
            d = d.filter(pl.col("valueCategory") == "cases")
        if (d["cadence"] == "week").any():  # monthly totals of a weekly series would only repeat it
            d = d.filter(pl.col("cadence") == "week")
        if (d["georegion"] == "CH").any():  # Switzerland with Liechtenstein only where FOPH gives no Swiss total
            d = d.filter(pl.col("georegion") != "CHFL")
        return d.select(
            pl.lit(name).alias("dataset"), pl.col("valueCategory").alias("metric"), "cadence",
            _foph_period_start(pl.col("temporal"), pl.col("cadence")).cast(pl.Utf8).alias("period_start"),
            "georegion", pl.col("agegroup").str.replace_all(" ", "", literal=True).alias("agegroup"), pl.col("type"),
            pl.col("value").cast(pl.Float64, strict=False), pl.col("incValue").cast(pl.Float64, strict=False).alias("inc_value"),
            pl.col("prctConsultations").cast(pl.Float64, strict=False).alias("share"),
            pl.col("dataComplete").str.to_uppercase().replace_strict({"TRUE": True, "FALSE": False, "T": True, "F": False},
                                                                     default=None, return_dtype=pl.Boolean).alias("complete"),
        ).filter(pl.col("period_start").is_not_null() & pl.col("value").is_not_null())

    with ThreadPoolExecutor(max_workers=4) as pool:
        parts = list(pool.map(one, list(FOPH_DATASETS)))
    failed = [n for n, p in zip(FOPH_DATASETS, parts) if p is None]
    if len(failed) > FOPH_MAX_FAILED:
        raise RuntimeError(f"FOPH: {len(failed)} exports failed ({', '.join(failed)})")
    frames = [p for p in parts if p is not None and p.height]
    if not frames:
        return _empty_df("foph_ch")
    return pl.concat(frames).sort(["dataset", "georegion", "period_start"])


# (sub-theme, topic, metric, England, regions, by age). England's flu, RSV and COVID-19 positivity come from ukhsa_resp.
UKHSA_MORE_METRICS: List[Tuple[str, str, str, bool, bool, bool]] = [
    ("respiratory", "Influenza", "influenza_testing_positivityByWeek", False, True, False),
    ("respiratory", "RSV", "RSV_testing_positivityByWeek", False, True, False),
    ("respiratory", "hMPV", "hMPV_testing_positivityByWeek", True, True, False),
    ("respiratory", "Adenovirus", "adenovirus_testing_positivityByWeek", True, True, False),
    ("respiratory", "Parainfluenza", "parainfluenza_testing_positivityByWeek", True, True, False),
    ("respiratory", "Rhinovirus", "rhinovirus_testing_positivityByWeek", True, True, False),
    ("respiratory", "Influenza", "influenza_healthcare_hospitalAdmissionRateByWeek", True, True, True),
    ("respiratory", "Influenza", "influenza_healthcare_ICUHDUadmissionRateByWeek", True, True, True),
    ("respiratory", "RSV", "RSV_healthcare_admissionRateByWeek", True, False, True),
    ("respiratory", "COVID-19", "COVID-19_deaths_ONSRegByWeek", True, False, False),
    ("vaccine_preventable", "Measles", "measles_cases_casesByOnsetWeek", True, True, True),
    ("childhood_illness", "Scarlet-fever", "scarlet-fever_syndromic_consultationRateByWeek", True, False, False),
    ("invasive_bacterial_infections", "iGAS", "iGAS_cases_countByWeek", True, False, False),
]
UKHSA_REGIONS = ("East Midlands", "East of England", "London", "North East", "North West", "South East", "South West",
                 "West Midlands", "Yorkshire and Humber")
UKHSA_MAX_PAGES = 40  # 365 rows a page: an age-split weekly series since 2017 is about 30


def fetch_ukhsa_more(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """Every page of each UKHSA metric in UKHSA_MORE_METRICS, for England and (where listed) its nine regions."""
    jobs = []
    for sub, topic, metric, eng, regions, by_age in UKHSA_MORE_METRICS:
        geos = ([("Nation", "England")] if eng else []) + ([("UKHSA Region", r) for r in UKHSA_REGIONS] if regions else [])
        for gtype, geo in geos:
            q = {"page_size": 365, **({} if by_age else {"age": "all"})}
            jobs.append(f"{FEED_SPECS['ukhsa_more']['source_url']}{sub}/topics/{urllib.parse.quote(topic)}/geography_types/"
                        f"{urllib.parse.quote(gtype)}/geographies/{urllib.parse.quote(geo)}/metrics/{metric}?{urllib.parse.urlencode(q)}")

    def one(url: str) -> Optional[List[Dict[str, Any]]]:
        out: List[Dict[str, Any]] = []
        nxt: Optional[str] = url
        for _ in range(UKHSA_MAX_PAGES):
            if not nxt:
                return out
            try:
                payload = json.loads(http_get(nxt, 60))
            except Exception as exc:
                logger.warning("UKHSA %s: %s", nxt, exc)
                return None
            for r in payload.get("results") or []:
                if r.get("sex") not in (None, "all") or r.get("stratum") not in (None, "default"):
                    continue
                v = _safe_float(r.get("metric_value"))
                if v is None or not r.get("date"):
                    continue
                out.append({"metric": r.get("metric"), "geography": r.get("geography"), "geography_code": r.get("geography_code"),
                            "date": str(r["date"])[:10], "age": str(r.get("age") or "all"), "value": v,
                            "in_delay": bool(r.get("in_reporting_delay_period"))})
            nxt = payload.get("next")
        logger.warning("UKHSA %s: more than %d pages; the rest is left out", url, UKHSA_MAX_PAGES)
        return out

    with ThreadPoolExecutor(max_workers=4) as pool:
        parts = list(pool.map(one, jobs))
    failed = sum(p is None for p in parts)
    if failed > len(jobs) // 4:
        raise RuntimeError(f"UKHSA: {failed} of {len(jobs)} metric requests failed")
    rows = [r for p in parts if p for r in p]
    if not rows:
        return _empty_df("ukhsa_more")
    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["ukhsa_more"])
    return df.unique(["metric", "geography", "date", "age"], keep="last").sort(["metric", "geography", "age", "date"])


CHP_NID_FIRST_YEAR = 2010
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def fetch_chp_hk(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """CHP Flu Express (weekly, 2014 on) and the monthly notifiable-disease tables (one CSV a year), long format."""
    base = FEED_SPECS["chp_hk"]["source_url"]
    fx = pl.read_csv(io.BytesIO(http_get(f"{base}flux_data.csv", 60)), infer_schema=False)
    fx = fx.rename({c: c.lstrip("﻿").strip() for c in fx.columns})
    if {"From", "To"} - set(fx.columns):
        raise RuntimeError("Flu Express: From/To columns missing; the layout changed")
    value_cols = [c for c in fx.columns if c not in ("Year", "Week", "From", "To")]
    flu = fx.select(
        pl.col("From").str.strptime(pl.Date, "%d/%m/%Y", strict=False).cast(pl.Utf8).alias("period_start"),
        pl.col("To").str.strptime(pl.Date, "%d/%m/%Y", strict=False).cast(pl.Utf8).alias("period_end"), *value_cols,
    ).unpivot(index=["period_start", "period_end"], on=value_cols, variable_name="name", value_name="raw").select(
        pl.lit("flu_express").alias("dataset"), "name", "period_start", "period_end",
        pl.col("raw").cast(pl.Float64, strict=False).alias("value"))

    def year(y: int) -> Optional[pl.DataFrame]:
        try:
            d = pl.read_csv(io.BytesIO(http_get(f"{base}nid{y}en.csv", 60)), infer_schema=False)
        except Exception as exc:
            logger.warning("CHP notifiable %s: %s", y, exc)
            return None
        d = d.rename({c: c.lstrip("﻿").strip() for c in d.columns})
        months = [m for m in _MONTHS if m in d.columns]
        if "Disease" not in d.columns or not months:
            raise RuntimeError(f"CHP notifiable {y}: the table layout changed")
        long = d.select(pl.col("Disease").str.strip_chars().alias("name"), *months).unpivot(
            index="name", on=months, variable_name="m", value_name="raw")
        mi = {m: i + 1 for i, m in enumerate(_MONTHS)}
        start = pl.date(pl.lit(y), pl.col("m").replace_strict(mi, return_dtype=pl.Int32), 1)
        return long.select(pl.lit("notifiable").alias("dataset"), "name", start.cast(pl.Utf8).alias("period_start"),
                           (start.dt.offset_by("1mo") - timedelta(days=1)).cast(pl.Utf8).alias("period_end"),
                           pl.col("raw").cast(pl.Float64, strict=False).alias("value"))

    years = list(range(CHP_NID_FIRST_YEAR, date.today().year + 1))
    with ThreadPoolExecutor(max_workers=4) as pool:
        nid = list(pool.map(year, years))
    if nid[-1] is None and (len(nid) < 2 or nid[-2] is None):  # January may come before the new year's file
        raise RuntimeError("CHP notifiable: no table for this year or last")
    out = pl.concat([flu, *[n for n in nid if n is not None]]).filter(pl.col("value").is_not_null() & pl.col("period_start").is_not_null())
    return out.sort(["dataset", "name", "period_start"])


FLUVAX_SEASONS = 6


def fetch_cdc_fluvax(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """FluVaxView seasonal influenza coverage by age, for the latest seasons, states and HHS regions (counties left out)."""
    first = date.today().year - FLUVAX_SEASONS
    where = (f"vaccine = 'Seasonal Influenza' and dimension_type = 'Age' and geography_type != 'Counties' "
             f"and year_season >= '{first}'")
    df = _socrata_all(http_get, "vh55-3he6", "geography,year_season,month,dimension,coverage_estimate,_95_ci,population_sample_size", where)
    if df.height == 0:
        return _empty_df("cdc_fluvax")
    y0 = pl.col("year_season").str.slice(0, 4).cast(pl.Int32, strict=False)
    mo = pl.col("month").cast(pl.Int32, strict=False)
    ci = pl.col("_95_ci").str.extract_groups(r"([\d.]+)\s*to\s*([\d.]+)")
    out = df.select(
        pl.col("geography").str.strip_chars(), pl.col("year_season").alias("season"),
        # a season runs July to June: months 7-12 fall in its first year
        pl.date(pl.when(mo >= 7).then(y0).otherwise(y0 + 1), mo, 1).cast(pl.Utf8).alias("month_start"),
        pl.col("dimension").str.strip_chars().alias("age"),
        pl.col("coverage_estimate").cast(pl.Float64, strict=False).alias("coverage"),
        ci.struct.field("1").cast(pl.Float64, strict=False).alias("lower"),
        ci.struct.field("2").cast(pl.Float64, strict=False).alias("upper"),
        pl.col("population_sample_size").cast(pl.Float64, strict=False).cast(pl.Int64).alias("sample_size"),
    ).filter(pl.col("coverage").is_not_null() & pl.col("month_start").is_not_null())
    return out.unique(["geography", "month_start", "age"], keep="last").sort(["geography", "age", "month_start"])


PHS_RESOURCES: Dict[str, Tuple[str, str]] = {  # CKAN resource id -> (dataset, part)
    "d08c0fbd-71e3-47b3-8957-e47490a130b9": ("cases", "scotland"),
    "212412ba-cff2-43b9-bd40-f8d80688d8bf": ("cases", "board"),
    "35115613-9d59-4dc5-86ba-69fb942f7f35": ("admissions", "scotland"),
    "f2ae2048-cc16-4b9e-9500-9f8075cc0012": ("admissions", "board"),
    "29a6b2a7-59d1-4ef4-9438-0fe403f7cf70": ("admissions", "age"),
    "573f3110-1693-4e09-816c-a0a74685c8ce": ("positivity", "scotland"),
    "a4202b9a-8ac2-4206-9b1c-e7589e2186a3": ("positivity", "age"),
    "86d1fcd8-a013-4bb6-b705-c7408dd5d439": ("icu", "scotland"),
    "71386655-e276-4565-bb1e-484a7d530c87": ("beds", "scotland"),
    "f93b7351-d4b0-4b3e-bd19-bc997ee8b55c": ("beds", "board"),
}
_PHS_VALUE = {"cases": ("NumberCasesPerWeek", "RateCasesPerWeek"), "admissions": ("NumberAdmissionsPerWeek", "RateAdmissionsPerWeek"),
              "positivity": ("PositivityPercentage", None), "icu": ("NumberAdmissionsPerWeek", None),
              "beds": ("SevenDayAverageInpatients", None)}
PHS_SCOTLAND = "S92000003"


def fetch_phs_scot(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    """PHS's weekly respiratory tables, resolved through the CKAN package (resource file names change between releases)."""
    pkg = json.loads(http_get("https://www.opendata.nhs.scot/api/3/action/package_show?id="
                              "viral-respiratory-diseases-including-influenza-and-covid-19-data-in-scotland", 60))
    urls = {r.get("id"): r.get("url") for r in (pkg.get("result") or {}).get("resources") or []}
    missing = [rid for rid in PHS_RESOURCES if not urls.get(rid)]
    if len(missing) > 2:
        raise RuntimeError(f"PHS: {len(missing)} of {len(PHS_RESOURCES)} resources gone from the package")

    def one(rid: str) -> Optional[pl.DataFrame]:
        ds, part = PHS_RESOURCES[rid]
        try:
            d = pl.read_csv(io.BytesIO(http_get(urls[rid], 120)), infer_schema=False)
        except Exception as exc:
            logger.warning("PHS %s/%s: %s", ds, part, exc)
            return None
        d = d.rename({c: c.lstrip("﻿").strip() for c in d.columns})
        val, rate = _PHS_VALUE[ds]
        if val not in d.columns or "WeekBeginning" not in d.columns:
            raise RuntimeError(f"PHS {ds}/{part}: columns changed ({', '.join(d.columns[:12])})")
        if "Sex" in d.columns:
            d = d.filter(pl.col("Sex") == "Total")
        code = pl.col("HBcode") if "HBcode" in d.columns else pl.col("Country") if "Country" in d.columns else pl.lit(PHS_SCOTLAND)
        name = pl.col("HBName") if "HBName" in d.columns else pl.lit("Scotland")
        num = lambda c: (pl.col(c).cast(pl.Float64, strict=False) if c and c in d.columns else pl.lit(None, dtype=pl.Float64))
        out = d.select(
            pl.lit(ds).alias("dataset"), pl.col("Pathogen").str.strip_chars().alias("pathogen"), code.alias("geo_code"),
            name.str.strip_chars().alias("geo_name"),
            (pl.col("AgeGroup").str.strip_chars() if "AgeGroup" in d.columns else pl.lit("Total")).alias("age"),
            pl.col("WeekBeginning").str.strptime(pl.Date, "%Y%m%d", strict=False).cast(pl.Utf8).alias("week_start"),
            num(val).alias("value"), num(rate).alias("rate"),
            num("PositiveCount").cast(pl.Int64).alias("positive"), num("TotalSamples").cast(pl.Int64).alias("tested"),
        )
        if part == "board":  # the board tables repeat Scotland's total and add the Golden Jubilee hospital: both left out
            out = out.filter(pl.col("geo_code").str.starts_with("S08"))
        return out.with_columns(pl.when(pl.col("age") == "Total").then(pl.lit("all")).otherwise(pl.col("age")).alias("age"))

    with ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(one, [rid for rid in PHS_RESOURCES if urls.get(rid)]))
    if sum(p is None for p in parts) + len(missing) > 2:
        raise RuntimeError("PHS: too many tables failed to download")
    df = pl.concat([p for p in parts if p is not None])
    df = df.filter(pl.col("value").is_not_null() & pl.col("week_start").is_not_null())
    return df.unique(["dataset", "pathogen", "geo_code", "age", "week_start"], keep="last").sort(
        ["dataset", "pathogen", "geo_code", "age", "week_start"])


JIHS_FIRST_WEEK = date(2023, 1, 2)  # the English IDWR tables start in 2023
JIHS_ARI_FIRST_WEEK = date(2025, 4, 7)  # ARI sentinel surveillance began in April 2025
JIHS_REFETCH_WEEKS = 8  # recent weeks are revised, so an incremental refresh refetches this many
_IDWR_FILES = (("sentinel", "teiten"), ("ari", "teitenari"), ("notifiable", "zensu"))


def _parse_idwr(text: str, table: str) -> List[Dict[str, Any]]:
    rows = list(csv.reader(io.StringIO(text.lstrip("﻿"))))
    head = next((i for i, r in enumerate(rows) if r and r[0].strip() == "Prefecture"), None)
    m = re.search(r"(\d+)\w*\s+week,\s*(\d{4})", " ".join(" ".join(r) for r in rows[:3]))
    if head is None or m is None or head + 1 >= len(rows):
        raise ValueError(f"IDWR {table}: header not found")
    monday = date.fromisocalendar(int(m.group(2)), int(m.group(1)), 1).isoformat()
    names, sub = rows[head], rows[head + 1]
    cols: List[Tuple[int, str, str]] = []
    disease = ""
    for j in range(1, len(names)):
        if names[j].strip():
            disease = re.sub(r"\s+", " ", names[j]).strip()
        kind = sub[j].strip().lower() if j < len(sub) else ""
        if disease and kind in ("current week", "per sentinel"):
            cols.append((j, disease, kind))
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def num(v: str) -> Optional[float]:
        v = v.strip()
        return 0.0 if v == "-" else _safe_float(v.replace(",", ""))

    for r in rows[head + 2:]:
        if not r or not r[0].strip():
            continue
        pref = r[0].strip()
        for j, dis, kind in cols:
            if j >= len(r):
                continue
            v = num(r[j])
            if v is None:
                continue
            rec = out.setdefault((pref, dis), {"table": table, "prefecture": pref, "disease": dis, "week_start": monday,
                                               "cases": None, "per_sentinel": None})
            if kind == "current week":
                rec["cases"] = int(v)
            else:
                rec["per_sentinel"] = v
    return [r for r in out.values() if r["cases"] is not None]


def fetch_jihs_idwr(http_get: Callable[[str, int], bytes], since: Optional[str] = None) -> pl.DataFrame:
    """IDWR weekly tables, one CSV per table and week. With `since` (the cache's latest week) only the last
    JIHS_REFETCH_WEEKS weeks before it onward are fetched; history carries over from the cache."""
    today = date.today()
    start = JIHS_FIRST_WEEK
    if since:
        try:
            start = max(start, date.fromisoformat(since) - timedelta(weeks=JIHS_REFETCH_WEEKS))
        except ValueError:
            pass
    start -= timedelta(days=start.weekday())
    weeks = []
    d = start
    while d + timedelta(days=6) < today:
        weeks.append(d)
        d += timedelta(weeks=1)
    base = FEED_SPECS["jihs_idwr"]["source_url"]
    jobs = [(w, table, f"{base}{w.isocalendar()[0]}/{w.isocalendar()[1]:02d}/{stem}{w.isocalendar()[1]:02d}.csv")
            for w in weeks for table, stem in _IDWR_FILES if not (table == "ari" and w < JIHS_ARI_FIRST_WEEK)]

    def one(job):
        w, table, url = job
        try:
            return job, _parse_idwr(http_get(url, 60).decode("utf-8", errors="replace"), table)
        except Exception as exc:
            if isinstance(exc, urllib.error.HTTPError):
                exc.close()  # a 404 holds its response open; the error text is all that is kept
            return job, RuntimeError(str(exc))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(one, jobs))
    rows: List[Dict[str, Any]] = []
    settled_failures = 0
    for (w, table, url), res in results:
        if isinstance(res, Exception):
            if w < today - timedelta(weeks=3) and table != "ari":  # the latest weeks may not be out yet
                settled_failures += 1
                logger.warning("IDWR %s: %s", url, res)
            continue
        rows.extend(res)
    settled = sum(1 for w, t, _ in jobs if w < today - timedelta(weeks=3) and t != "ari")
    if settled and settled_failures > max(2, settled // 10):
        raise RuntimeError(f"IDWR: {settled_failures} of {settled} weekly tables failed")
    if not rows:
        return _empty_df("jihs_idwr")
    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["jihs_idwr"])
    return df.unique(["table", "prefecture", "disease", "week_start"], keep="last").sort(["table", "disease", "prefecture", "week_start"])


_UKHSA_METRICS: List[Tuple[str, str, str]] = [
    ("influenza", "Influenza", "influenza_testing_positivityByWeek"),
    ("rsv", "RSV", "RSV_testing_positivityByWeek"),
    ("covid-19", "COVID-19", "COVID-19_testing_positivity7DayRolling"),
]


def _fetch_ukhsa_resp_checked(http_get: Callable[[str, int], bytes]) -> Tuple[pl.DataFrame, Optional[str]]:
    rows: List[Dict[str, Any]] = []
    cur_year = date.today().year
    years = (cur_year - 1, cur_year)
    success_count = 0
    failed_count = 0
    last_err: Optional[Exception] = None
    for norm_path, topic, metric in _UKHSA_METRICS:
        for yr in years:
            url = (
                f"https://api.ukhsa-dashboard.data.gov.uk/themes/infectious_disease/"
                f"sub_themes/respiratory/topics/{urllib.parse.quote(topic)}/"
                f"geography_types/Nation/geographies/England/metrics/{urllib.parse.quote(metric)}"
                f"?age=all&year={yr}&page_size=365"
            )
            try:
                raw = http_get(url, DEFAULT_HTTP_TIMEOUT_SEC)
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8"))
                success_count += 1
            except Exception as exc:
                logger.warning("UKHSA metric %s (%s) fetch failed: %s", metric, yr, exc)
                failed_count += 1
                last_err = exc
                continue
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                continue
            for rec in results:
                if not isinstance(rec, dict):
                    continue
                dt = _iso_date_str(rec.get("date"))
                val = _safe_float(rec.get("metric_value"))
                if not dt or val is None:
                    continue
                rows.append({
                    "location_id": "GB-ENG",
                    "geography": str(rec.get("geography") or "England"),
                    "pathogen": norm_path,
                    "metric": metric,
                    "week_end": dt,
                    "value": val,
                })
    if success_count == 0 and last_err is not None:
        raise last_err
    partial_err = f"Partial UKHSA fetch ({failed_count} metric request(s) failed)" if failed_count > 0 else None
    if not rows:
        return _empty_df("ukhsa_resp"), partial_err
    df = pl.DataFrame(rows, schema=FEED_SCHEMAS["ukhsa_resp"]).sort(
        ["pathogen", "week_end"], descending=[False, True]
    )
    return df, partial_err


def fetch_ukhsa_resp(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    return _fetch_ukhsa_resp_checked(http_get)[0]


_NEXTSTRAIN_SPECS: List[Dict[str, Any]] = [
    {
        "pathogen": "flu",
        "subtype": "A(H3N2)",
        "tree_url": "https://data.nextstrain.org/seasonal-flu_h3n2_ha_2y.json",
        "freq_url": "https://data.nextstrain.org/seasonal-flu_h3n2_ha_2y_tip-frequencies.json",
        "page_url": "https://nextstrain.org/seasonal-flu/h3n2/ha/2y",
        "provenance": "GISAID",
        "fixed_region": None,
        "clade_keys": ("subclade", "clade_membership"),
    },
    {
        "pathogen": "flu",
        "subtype": "A(H1N1)pdm09",
        "tree_url": "https://data.nextstrain.org/seasonal-flu_h1n1pdm_ha_2y.json",
        "freq_url": "https://data.nextstrain.org/seasonal-flu_h1n1pdm_ha_2y_tip-frequencies.json",
        "page_url": "https://nextstrain.org/seasonal-flu/h1n1pdm/ha/2y",
        "provenance": "GISAID",
        "fixed_region": None,
        "clade_keys": ("subclade", "clade_membership"),
    },
    {
        "pathogen": "covid-19",
        "subtype": "SARS-CoV-2",
        "tree_url": "https://data.nextstrain.org/ncov_open_north-america_6m.json",
        "freq_url": "https://data.nextstrain.org/ncov_open_north-america_6m_tip-frequencies.json",
        "page_url": "https://nextstrain.org/ncov/open/north-america/6m",
        "provenance": "GenBank",
        "fixed_region": "North America",
        "clade_keys": ("clade_membership", "Nextclade_pango"),
    },
    {
        "pathogen": "covid-19",
        "subtype": "SARS-CoV-2",
        "tree_url": "https://data.nextstrain.org/ncov_open_europe_6m.json",
        "freq_url": "https://data.nextstrain.org/ncov_open_europe_6m_tip-frequencies.json",
        "page_url": "https://nextstrain.org/ncov/open/europe/6m",
        "provenance": "GenBank",
        "fixed_region": "Europe",
        "clade_keys": ("clade_membership", "Nextclade_pango"),
    },
]


# GISAID's terms bar passing its data on to anyone who is not a GISAID user, so clade frequencies from
# GISAID-based builds are shown only in the briefing, credited and linked to Nextstrain, and never enter the
# indicator store or its public API. Builds of open GenBank data have no such limit.
NEXTSTRAIN_OPEN_SUBTYPES = frozenset(s["subtype"] for s in _NEXTSTRAIN_SPECS if s["provenance"] != "GISAID")


def nextstrain_source(subtype: str, region: str) -> Dict[str, str]:
    """The Nextstrain page and data provenance behind one subtype's clade frequencies in a region."""
    for spec in _NEXTSTRAIN_SPECS:
        if spec["subtype"] == subtype and spec["fixed_region"] in (None, region):
            return {"url": spec["page_url"], "provenance": spec["provenance"]}
    return {"url": "https://nextstrain.org/", "provenance": ""}


def _extract_nextstrain_leaves(
    tree_data: Dict[str, Any],
    clade_keys: Tuple[str, ...],
) -> Dict[str, Tuple[str, str]]:
    """Iteratively extract tip_name -> (region, clade_label) from Auspice v2 JSON."""
    leaves: Dict[str, Tuple[str, str]] = {}
    root = tree_data.get("tree") if isinstance(tree_data, dict) else None
    if not isinstance(root, dict):
        return leaves
    stack: List[Dict[str, Any]] = [root]
    while stack:
        node = stack.pop()
        children = node.get("children")
        if isinstance(children, list) and children:
            stack.extend(c for c in children if isinstance(c, dict))
            continue
        name = node.get("name")
        if not name:
            continue
        attrs = node.get("node_attrs") or {}
        region_val = ""
        reg_obj = attrs.get("region")
        if isinstance(reg_obj, dict):
            region_val = str(reg_obj.get("value") or "").strip()
        clade_val = ""
        for k in clade_keys:
            c_obj = attrs.get(k)
            if isinstance(c_obj, dict) and c_obj.get("value"):
                v = str(c_obj["value"]).strip()
                if v and v.lower() not in {"unassigned", "unknown", "na"}:
                    clade_val = v
                    break
        if clade_val:
            leaves[str(name)] = (region_val, clade_val)
    return leaves


def _aggregate_nextstrain_dataset(
    spec: Dict[str, Any],
    tree_data: Dict[str, Any],
    freq_data: Dict[str, Any],
    max_pivots: int = 16,
) -> List[Dict[str, Any]]:
    pivots = freq_data.get("pivots")
    if not isinstance(pivots, list) or not pivots:
        return []
    leaves = _extract_nextstrain_leaves(tree_data, spec["clade_keys"])
    if not leaves:
        return []

    target_regions = (
        {spec["fixed_region"]}
        if spec["fixed_region"]
        else {"North America", "Europe"}
    )
    n_pivots = len(pivots)
    start_idx = max(0, n_pivots - max_pivots)

    # Accumulate clade sums per (region, pivot_idx)
    totals: Dict[Tuple[str, int], Dict[str, float]] = {}
    for tip_name, meta in leaves.items():
        reg_val, clade_val = meta
        reg = spec["fixed_region"] or reg_val
        if reg not in target_regions:
            continue
        tip_entry = freq_data.get(tip_name)
        if not isinstance(tip_entry, dict):
            continue
        freqs = tip_entry.get("frequencies")
        if not isinstance(freqs, list):
            continue
        limit = min(len(freqs), n_pivots)
        for idx in range(start_idx, limit):
            fv = _safe_float(freqs[idx])
            if fv is None or fv <= 0.0:
                continue
            bucket = totals.setdefault((reg, idx), {})
            bucket[clade_val] = bucket.get(clade_val, 0.0) + fv

    out: List[Dict[str, Any]] = []
    for (reg, idx), clade_map in totals.items():
        denom = sum(clade_map.values())
        if denom <= 0.0:
            continue
        iso_dt = _decimal_year_to_iso(float(pivots[idx]))
        # Normalize to region total = 1.0, sort major clades + fold tiny <0.02 into Other
        sorted_items = sorted(clade_map.items(), key=lambda kv: kv[1], reverse=True)
        other_sum = 0.0
        kept: List[Tuple[str, float]] = []
        for idx_rank, (clade_name, raw_sum) in enumerate(sorted_items):
            share = raw_sum / denom
            if idx_rank < 6 and share >= 0.015:
                kept.append((clade_name, round(share, 4)))
            else:
                other_sum += share
        if other_sum >= 0.005:
            kept.append(("Other", round(other_sum, 4)))
        for clade_name, share in kept:
            out.append({
                "pathogen": spec["pathogen"],
                "subtype": spec["subtype"],
                "region": reg,
                "date": iso_dt,
                "clade": clade_name,
                "frequency": share,
            })
    return out


def _fetch_nextstrain_clades_checked(http_get: Callable[[str, int], bytes]) -> Tuple[pl.DataFrame, Optional[str]]:
    all_rows: List[Dict[str, Any]] = []
    success_count = 0
    failed_count = 0
    last_err: Optional[Exception] = None
    for spec in _NEXTSTRAIN_SPECS:
        try:
            tree_bytes = http_get(spec["tree_url"], DEFAULT_HTTP_TIMEOUT_SEC)
            freq_bytes = http_get(spec["freq_url"], DEFAULT_HTTP_TIMEOUT_SEC)
            if tree_bytes[:2] == b"\x1f\x8b":
                tree_bytes = gzip.decompress(tree_bytes)
            if freq_bytes[:2] == b"\x1f\x8b":
                freq_bytes = gzip.decompress(freq_bytes)
            tree_data = json.loads(tree_bytes.decode("utf-8"))
            freq_data = json.loads(freq_bytes.decode("utf-8"))
            success_count += 1
        except Exception as exc:
            logger.warning("Nextstrain fetch failed for %s: %s", spec["subtype"], exc)
            failed_count += 1
            last_err = exc
            continue
        all_rows.extend(_aggregate_nextstrain_dataset(spec, tree_data, freq_data))
    if success_count == 0 and last_err is not None:
        raise last_err
    partial_err = f"Partial Nextstrain fetch ({failed_count} tree(s) failed)" if failed_count > 0 else None
    if not all_rows:
        return _empty_df("nextstrain_clades"), partial_err
    df = pl.DataFrame(all_rows, schema=FEED_SCHEMAS["nextstrain_clades"]).sort(
        ["pathogen", "subtype", "region", "date", "frequency"],
        descending=[False, False, False, True, True],
    )
    return df, partial_err


def fetch_nextstrain_clades(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    return _fetch_nextstrain_clades_checked(http_get)[0]


_ECDC_RAW_BASE = "https://raw.githubusercontent.com/EU-ECDC/Respiratory_viruses_weekly_data/main/data"
_ECDC_FILES: Tuple[Tuple[str, str], ...] = (
    ("sentinel_positivity", f"{_ECDC_RAW_BASE}/sentinelTestsDetectionsPositivity.csv"),
    ("ili_ari", f"{_ECDC_RAW_BASE}/ILIARIRates.csv"),
    ("sari", f"{_ECDC_RAW_BASE}/SARIRates.csv"),
)


def _fetch_ecdc_erviss_checked(http_get: Callable[[str, int], bytes]) -> Tuple[pl.DataFrame, Optional[str]]:
    """Fetch weekly European respiratory surveillance CSVs from ECDC ERVISS."""
    cutoff = _cutoff_date_str(540)
    dedup: Dict[Tuple[str, str, str, str], Dict[str, Any]] = {}
    success_count = 0
    failed_count = 0
    last_err: Optional[Exception] = None

    def _loc_for(country_name: Any) -> Optional[Tuple[str, str]]:
        cname = str(country_name or "").strip()
        if not cname:
            return None
        if cname.lower() in {"eu/eea", "eu-eea", "eu"}:
            return ("EU", "EU/EEA")
        code = resolve_eu_location_id(None, cname)
        return (code, cname) if code else None

    for kind, url in _ECDC_FILES:
        try:
            raw = http_get(url, DEFAULT_HTTP_TIMEOUT_SEC)
            if raw[:2] == b"\x1f\x8b":
                raw = gzip.decompress(raw)
            text = raw.decode("utf-8", errors="replace")
            success_count += 1
        except Exception as exc:
            logger.warning("ECDC ERVISS fetch failed for %s: %s", kind, exc)
            failed_count += 1
            last_err = exc
            continue

        for rec in csv.DictReader(io.StringIO(text)):
            age = str(rec.get("age") or "").strip().lower()
            if age != "total":
                continue
            wk = _iso_yearweek_to_sunday(rec.get("yearweek"))
            if not wk or wk < cutoff:
                continue
            val = _safe_float(rec.get("value"))
            if val is None or val < 0.0:
                continue
            loc = _loc_for(rec.get("countryname"))
            if not loc:
                continue
            loc_id, cname = loc

            if kind == "sentinel_positivity":
                if str(rec.get("indicator") or "").strip().lower() != "positivity":
                    continue
                subtype_raw = str(rec.get("pathogensubtype") or "").strip().lower()
                if subtype_raw and subtype_raw not in {"total", "sars-cov-2", "rsv"}:
                    continue
                norm_p = normalize_pathogen_name(rec.get("pathogen"))
                if norm_p not in {"flu", "covid-19", "rsv"}:
                    continue
                ind = "sentinel_positivity"
                path_val = norm_p
                unit = "%"
            elif kind == "ili_ari":
                ind_raw = str(rec.get("indicator") or "").strip()
                if ind_raw == "ILIconsultationrate":
                    ind = "ili_rate"
                elif ind_raw == "ARIconsultationrate":
                    ind = "ari_rate"
                else:
                    continue
                path_val = "syndromic"
                unit = "per 100k"
            else:
                if str(rec.get("indicator") or "").strip() != "SARIrate":
                    continue
                ind = "sari_rate"
                path_val = "syndromic"
                unit = "per 100k"

            dkey = (loc_id, ind, path_val, wk)
            if dkey not in dedup:
                dedup[dkey] = {
                    "location_id": loc_id,
                    "country_name": cname,
                    "indicator": ind,
                    "pathogen": path_val,
                    "week_end": wk,
                    "value": round(val, 2),
                    "unit": unit,
                }

    if success_count == 0 and last_err is not None:
        raise last_err
    partial_err = f"Partial ECDC ERVISS fetch ({failed_count} CSV file(s) failed)" if failed_count > 0 else None
    if not dedup:
        return _empty_df("ecdc_erviss"), partial_err
    df = pl.DataFrame(list(dedup.values()), schema=FEED_SCHEMAS["ecdc_erviss"]).sort(
        ["location_id", "indicator", "pathogen", "week_end"],
        descending=[False, False, False, True],
    )
    return df, partial_err


def fetch_ecdc_erviss(http_get: Callable[[str, int], bytes]) -> pl.DataFrame:
    return _fetch_ecdc_erviss_checked(http_get)[0]


_FEED_CHECKED_FETCHERS: Dict[str, Callable[[Callable[[str, int], bytes]], Tuple[pl.DataFrame, Optional[str]]]] = {
    "cdc_nwss": lambda g: (fetch_cdc_nwss(g), None),
    "cdc_cfa_rt": lambda g: (fetch_cdc_cfa_rt(g), None),
    "cdc_nssp_ed": lambda g: (fetch_cdc_nssp_ed(g), None),
    "cdc_nrevss": lambda g: (fetch_cdc_nrevss(g), None),
    "delphi_fluview": lambda g: (fetch_delphi_fluview(g), None),
    "who_flunet": lambda g: (fetch_who_flunet(g), None),
    "ukhsa_resp": _fetch_ukhsa_resp_checked,
    "nextstrain_clades": _fetch_nextstrain_clades_checked,
    "ecdc_erviss": _fetch_ecdc_erviss_checked,
    "drc_ebola_ocha": lambda g: (fetch_drc_ebola_ocha(g), None),
    "who_don_drc": lambda g: (fetch_who_don_drc(g), None),
    "bdbv_delays": lambda g: (fetch_bdbv_delays(g), None),
    "who_fluid": lambda g: (fetch_who_fluid(g), None),
    "who_dengue": lambda g: (fetch_who_dengue(g), None),
    "rki_resp": lambda g: (fetch_rki_resp(g), None),
    "cdc_nndss": lambda g: (fetch_cdc_nndss(g), None),
    "who_measles": lambda g: (fetch_who_measles(g), None),
    "infodengue_br": lambda g: (fetch_infodengue_br(g), None),
    "cdc_nhsn_hrd": lambda g: (fetch_cdc_nhsn_hrd(g), None),
    "cdc_respnet": lambda g: (fetch_cdc_respnet(g), None),
    "cdc_ww_targeted": lambda g: (fetch_cdc_ww_targeted(g), None),
    "who_gho": lambda g: (fetch_who_gho(g), None),
    "phac_rvdss": lambda g: (fetch_phac_rvdss(g), None),
    "who_covid": lambda g: (fetch_who_covid(g), None),
    "nchs_deaths": lambda g: (fetch_nchs_deaths(g), None),
    "sentinelles_fr": lambda g: (fetch_sentinelles_fr(g), None),
    "foph_ch": lambda g: (fetch_foph_ch(g), None),
    "ukhsa_more": lambda g: (fetch_ukhsa_more(g), None),
    "chp_hk": lambda g: (fetch_chp_hk(g), None),
    "cdc_fluvax": lambda g: (fetch_cdc_fluvax(g), None),
    "phs_scot": lambda g: (fetch_phs_scot(g), None),
    "jihs_idwr": lambda g: (fetch_jihs_idwr(g), None),
}

# Feeds whose fetcher takes the cache's latest date and fetches only from a little before it (the rest of the
# history carries over through "accumulate"). Each needs an "accumulate" column.
_FEED_INCREMENTAL: Dict[str, Callable[[Callable[[str, int], bytes], Optional[str]], Tuple[pl.DataFrame, Optional[str]]]] = {
    "jihs_idwr": lambda g, since: (fetch_jihs_idwr(g, since=since), None),
}


def _fetch_feed(fid: str, http_get: Callable[[str, int], bytes], since: Optional[str]) -> Tuple[pl.DataFrame, Optional[str]]:
    """One feed's (frame, partial error), fetched and parsed in this process."""
    if fid in _FEED_INCREMENTAL:
        return _FEED_INCREMENTAL[fid](http_get, since)
    return _FEED_CHECKED_FETCHERS[fid](http_get)


# The real refresh fetches and parses each feed in a short-lived child process (VIZ_FEED_ISOLATE=0 turns this off).
# Parsing is CPU-bound Python (json, csv, per-row loops) and holds the GIL; run on the HTTP server's threads, four
# parsers starved every request thread for the whole refresh, and handlers that make many file syscalls (each one
# a GIL handoff) took tens of seconds. The child writes the frame as Parquet, which is how feeds are cached anyway.
_ISOLATE_FETCH = os.environ.get("VIZ_FEED_ISOLATE", "1").strip().lower() not in ("0", "false", "off", "no")
_CHILD_CODE = (
    "import sys; sys.path.insert(0, sys.argv[1]); "
    "from core._bootstrap import ensure_viz_package; ensure_viz_package(); "
    "from viz.core.briefing_feeds import _fetch_feed_child; _fetch_feed_child(*sys.argv[2:])"
)


class FeedFetchError(RuntimeError):
    """A feed fetch that failed in the child process; its message is the child's exception text."""


def _fetch_feed_child(fid: str, since: str, out_dir: str) -> None:
    """Child-process entry point: fetch one feed, write feed.parquet and result.json into out_dir."""
    out = Path(out_dir)
    result: Dict[str, Any] = {"error": None, "partial": None}
    try:
        df, partial = _fetch_feed(fid, _default_http_get, since or None)
        result["partial"] = partial
        df.write_parquet(out / "feed.parquet")
    except Exception as exc:
        result["error"] = str(exc)
    (out / "result.json").write_text(json.dumps(result), encoding="utf-8")


def _fetch_feed_isolated(fid: str, since: Optional[str]) -> Tuple[pl.DataFrame, Optional[str]]:
    """`_fetch_feed` with the default fetcher, run in a child process; raises like the in-process call."""
    from viz.core.paths import APP_DIR

    with tempfile.TemporaryDirectory(prefix=f"viz-feed-{fid}-") as td:
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD_CODE, str(APP_DIR), fid, since or "", td],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace",
        )
        for line in (proc.stderr or "").splitlines()[-20:]:
            if line.strip():
                logger.info("Briefing feed %s: %s", fid, line)
        res_path = Path(td) / "result.json"
        if proc.returncode != 0 or not res_path.is_file():
            tail = next((ln for ln in reversed((proc.stderr or "").splitlines()) if ln.strip()), "")
            raise FeedFetchError(f"fetch process exited with code {proc.returncode}: {tail}".strip())
        res = json.loads(res_path.read_text(encoding="utf-8"))
        if res.get("error") is not None:
            raise FeedFetchError(res["error"])
        return pl.read_parquet(Path(td) / "feed.parquet"), res.get("partial")


_FEED_FETCHERS: Dict[str, Callable[[Callable[[str, int], bytes]], pl.DataFrame]] = {
    "cdc_nwss": fetch_cdc_nwss,
    "cdc_cfa_rt": fetch_cdc_cfa_rt,
    "cdc_nssp_ed": fetch_cdc_nssp_ed,
    "cdc_nrevss": fetch_cdc_nrevss,
    "delphi_fluview": fetch_delphi_fluview,
    "who_flunet": fetch_who_flunet,
    "ukhsa_resp": fetch_ukhsa_resp,
    "nextstrain_clades": fetch_nextstrain_clades,
    "ecdc_erviss": fetch_ecdc_erviss,
    "drc_ebola_ocha": fetch_drc_ebola_ocha,
    "who_don_drc": fetch_who_don_drc,
    "bdbv_delays": fetch_bdbv_delays,
    "who_fluid": fetch_who_fluid,
    "who_dengue": fetch_who_dengue,
    "rki_resp": fetch_rki_resp,
    "cdc_nndss": fetch_cdc_nndss,
    "who_measles": fetch_who_measles,
    "infodengue_br": fetch_infodengue_br,
    "cdc_nhsn_hrd": fetch_cdc_nhsn_hrd,
    "cdc_respnet": fetch_cdc_respnet,
    "cdc_ww_targeted": fetch_cdc_ww_targeted,
    "who_gho": fetch_who_gho,
    "phac_rvdss": fetch_phac_rvdss,
    "who_covid": fetch_who_covid,
    "nchs_deaths": fetch_nchs_deaths,
    "sentinelles_fr": fetch_sentinelles_fr,
    "foph_ch": fetch_foph_ch,
    "ukhsa_more": fetch_ukhsa_more,
    "chp_hk": fetch_chp_hk,
    "cdc_fluvax": fetch_cdc_fluvax,
    "phs_scot": fetch_phs_scot,
    "jihs_idwr": fetch_jihs_idwr,
}


# ---------------------------------------------------------------------------
# Feed Cache Store
# ---------------------------------------------------------------------------


def _extract_latest_week(df: pl.DataFrame) -> Optional[str]:
    if df.height == 0:
        return None
    for col in ("week_end", "date", "week_start"):
        if col in df.columns:
            val = df.select(pl.col(col).max()).item()
            if val:
                return str(val)[:10]
    return None


def _spec_version(feed_id: str) -> int:
    """Parser version of a feed: bump `version` in FEED_SPECS when a fix changes what gets cached."""
    return int(FEED_SPECS[feed_id].get("version") or 1)


def _entry_version(entry: Dict[str, Any]) -> int:
    v = entry.get("version")
    return int(v) if isinstance(v, int) and not isinstance(v, bool) else 1


def _conform_to_schema(df: pl.DataFrame, feed_id: str) -> pl.DataFrame:
    """Add any column a cache written by an older parser lacks, as nulls, so readers never KeyError."""
    schema = FEED_SCHEMAS.get(feed_id) or {}
    missing = [pl.lit(None, dtype=dt).alias(col) for col, dt in schema.items() if col not in df.columns]
    return df.with_columns(missing) if missing else df


class BriefingFeedStore:
    """Thread-safe Parquet & metadata cache for external epidemiological feeds."""

    def __init__(
        self,
        data_dir: Path,
        fetcher: Optional[Callable[[str, int], bytes]] = None,
    ) -> None:
        self.data_dir = Path(data_dir)
        self.feeds_dir = self.data_dir / "briefings"
        self.meta_path = self.feeds_dir / "feeds_meta.json"
        self._fetcher: Callable[[str, int], bytes] = fetcher or _default_http_get
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._mem_cache: Dict[str, Tuple[int, pl.DataFrame]] = {}
        self._active_refreshes = 0
        self._refreshing = False
        self._last_refresh_started: Optional[str] = None
        self._last_refresh_finished: Optional[str] = None
        self._refresh_thread: Optional[threading.Thread] = None
        # Called (no arguments) after each refresh writes its results; errors are logged and ignored.
        self.on_refreshed: List[Callable[[], None]] = []

    def feed_path(self, feed_id: str) -> Path:
        if feed_id not in FEED_SPECS:
            raise ValueError(f"Unknown briefing feed: {feed_id}")
        return self.feeds_dir / f"{feed_id}.parquet"

    def _load_meta_unlocked(self) -> Dict[str, Any]:
        if not self.meta_path.is_file():
            return {"feeds": {}, "last_refresh_started": None, "last_refresh_finished": None}
        try:
            raw = json.loads(self.meta_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                raw.setdefault("feeds", {})
                return raw
        except Exception as exc:
            logger.warning("Failed reading %s: %s", self.meta_path, exc)
        return {"feeds": {}, "last_refresh_started": None, "last_refresh_finished": None}

    def _save_meta_unlocked(self, meta: Dict[str, Any]) -> None:
        _atomic_write_bytes(
            self.meta_path,
            json.dumps(meta, indent=2, sort_keys=True).encode("utf-8"),
        )

    def invalidate_memory_cache(self, feed_id: Optional[str] = None) -> None:
        with self._lock:
            if feed_id is None:
                self._mem_cache.clear()
            else:
                self._mem_cache.pop(feed_id, None)

    def read_feed(self, feed_id: str) -> Optional[pl.DataFrame]:
        """Return cached Parquet DataFrame if present, memoized by file mtime_ns."""
        pq_path = self.feed_path(feed_id)
        try:
            stat = pq_path.stat()
        except FileNotFoundError:
            with self._lock:
                self._mem_cache.pop(feed_id, None)
            return None
        mtime_ns = stat.st_mtime_ns
        with self._lock:
            cached = self._mem_cache.get(feed_id)
            if cached is not None and cached[0] == mtime_ns:
                return cached[1]
        df = _conform_to_schema(pl.read_parquet(pq_path), feed_id)
        with self._lock:
            self._mem_cache[feed_id] = (mtime_ns, df)
        return df

    def _is_entry_stale(
        self,
        feed_id: str,
        entry: Dict[str, Any],
        now_ts: float,
        *,
        max_age_hours: Optional[float] = None,
    ) -> bool:
        pq_path = self.feed_path(feed_id)
        if not pq_path.is_file():
            return True
        fetched_ts = entry.get("fetched_epoch")
        if not isinstance(fetched_ts, (int, float)):
            return True
        if _entry_version(entry) < _spec_version(feed_id):
            return True  # cached with an older parser: refetch on the next cycle
        spec_ttl = float(FEED_SPECS[feed_id]["ttl_hours"])
        eff_ttl = min(spec_ttl, float(max_age_hours)) if max_age_hours is not None else spec_ttl
        ttl_sec = max(60.0, eff_ttl * 3600.0)
        return (now_ts - float(fetched_ts)) > ttl_sec

    def get_status(self, *, max_age_hours: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            meta = self._load_meta_unlocked()
            refreshing = self._refreshing
            started = self._last_refresh_started or meta.get("last_refresh_started")
            finished = self._last_refresh_finished or meta.get("last_refresh_finished")

        now_ts = time.time()
        feeds_meta = meta.get("feeds") or {}
        out_feeds: Dict[str, Dict[str, Any]] = {}
        any_cached = False
        for feed_id, spec in FEED_SPECS.items():
            pq_path = self.feed_path(feed_id)
            cached = pq_path.is_file()
            if cached:
                any_cached = True
            entry = dict(feeds_meta.get(feed_id) or {})
            out_feeds[feed_id] = {
                "id": feed_id,
                "label": spec["label"],
                "scope": spec["scope"],
                "source_url": spec["source_url"],
                "description": spec["description"],
                "ttl_hours": spec["ttl_hours"],
                "cached": cached,
                "stale": self._is_entry_stale(feed_id, entry, now_ts, max_age_hours=max_age_hours),
                "fetched_at": entry.get("fetched_at"),
                "rows": entry.get("rows", 0),
                "latest_week": entry.get("latest_week"),
                "error": entry.get("error"),
            }
        return {
            "refreshing": refreshing,
            "any_cached": any_cached,
            "last_refresh_started": started,
            "last_refresh_finished": finished,
            "feeds": out_feeds,
        }

    def _cached_latest(self, fid: str, entry: Dict[str, Any]) -> Optional[str]:
        """The latest date in a complete cache written by this parser version, or None to fetch everything."""
        col = FEED_SPECS[fid].get("accumulate")
        path = self.feed_path(fid)
        if not col or entry.get("fetched_epoch") is None or _entry_version(entry) != _spec_version(fid) or not path.is_file():
            return None
        try:
            latest = pl.read_parquet(path, columns=[col])[col].max()
        except Exception:
            return None
        return str(latest) if latest is not None else None

    def refresh_sync(
        self,
        feed_ids: Optional[Sequence[str]] = None,
        force: bool = False,
        max_age_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Synchronously refresh requested feeds (or all feeds) and return status."""
        requested = list(feed_ids) if feed_ids else list(FEED_SPECS.keys())
        for fid in requested:
            if fid not in FEED_SPECS:
                raise ValueError(f"Unknown briefing feed: {fid}")

        with self._lock:
            self._active_refreshes += 1
            self._refreshing = True
            self._last_refresh_started = datetime.now(timezone.utc).isoformat()
        try:
            with self._refresh_lock:
                self._run_refresh_locked(requested, force=force, max_age_hours=max_age_hours)
        finally:
            with self._lock:
                self._active_refreshes = max(0, self._active_refreshes - 1)
                self._refreshing = self._active_refreshes > 0
        self._notify_refreshed()
        return self.get_status(max_age_hours=max_age_hours)

    def _notify_refreshed(self) -> None:
        for cb in list(self.on_refreshed):
            try:
                cb()
            except Exception as exc:
                logger.warning("Briefing refresh callback failed: %s", exc)

    def _run_refresh_locked(
        self,
        requested: List[str],
        force: bool = False,
        max_age_hours: Optional[float] = None,
    ) -> Dict[str, Any]:
        started_iso = datetime.now(timezone.utc).isoformat()
        with self._lock:
            meta = self._load_meta_unlocked()
            self._last_refresh_started = started_iso

        now_ts = time.time()
        feeds_meta = dict(meta.get("feeds") or {})
        to_fetch: List[str] = []
        for fid in requested:
            entry = feeds_meta.get(fid) or {}
            if force or self._is_entry_stale(fid, entry, now_ts, max_age_hours=max_age_hours):
                to_fetch.append(fid)

        results: Dict[str, Tuple[Optional[pl.DataFrame], Optional[str], Optional[str]]] = {}
        if to_fetch:
            workers = min(4, len(to_fetch))
            isolate = _ISOLATE_FETCH and self._fetcher is _default_http_get
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {}
                for fid in to_fetch:
                    since = self._cached_latest(fid, feeds_meta.get(fid) or {}) if fid in _FEED_INCREMENTAL else None
                    fut = (pool.submit(_fetch_feed_isolated, fid, since) if isolate
                           else pool.submit(_fetch_feed, fid, self._fetcher, since))
                    fut_map[fut] = fid
                for fut in as_completed(fut_map):
                    fid = fut_map[fut]
                    try:
                        df, partial_err = fut.result()
                        results[fid] = (df, None, partial_err)
                    except Exception as exc:
                        logger.warning("Briefing feed %s refresh failed: %s", fid, exc)
                        results[fid] = (None, str(exc), None)

        finished_iso = datetime.now(timezone.utc).isoformat()
        finished_epoch = time.time()

        # Persist Parquet files and update metadata cleanly without overwriting valid cache with empty/partial data
        with self._lock:
            meta = self._load_meta_unlocked()
            feeds_meta = dict(meta.get("feeds") or {})
            for fid, (df, err, partial_err) in results.items():
                prev = dict(feeds_meta.get(fid) or {})
                pq_path = self.feed_path(fid)
                has_existing_good = pq_path.is_file() and int(prev.get("rows") or 0) > 0
                has_existing_complete = has_existing_good and prev.get("fetched_epoch") is not None
                if err is None and df is not None:
                    if df.height == 0:
                        if has_existing_good:
                            prev["error"] = partial_err or "Upstream feed returned 0 rows; retaining cached data."
                            prev["last_attempt_at"] = finished_iso
                            feeds_meta[fid] = prev
                        else:
                            feeds_meta[fid] = {
                                **prev,
                                "rows": int(prev.get("rows") or 0),
                                "error": partial_err or "Upstream feed returned 0 rows.",
                                "last_attempt_at": finished_iso,
                            }
                        continue
                    if partial_err and has_existing_complete:
                        prev["error"] = f"{partial_err}; retaining complete cached data."
                        prev["last_attempt_at"] = finished_iso
                        feeds_meta[fid] = prev
                        continue
                    if has_existing_complete and _entry_version(prev) == _spec_version(fid):
                        df = _accumulate_history(fid, df, pq_path)
                    prev_rows = int(prev.get("rows") or 0)
                    if (
                        has_existing_good
                        and prev_rows >= _SHRINK_GUARD_MIN_ROWS
                        and df.height < prev_rows * _SHRINK_GUARD_RATIO
                    ):
                        # A sharp drop with no HTTP error usually means an upstream schema change broke parsing:
                        # keep the good cache (fetched_epoch unchanged, so the next cycle retries)
                        msg = (
                            f"Upstream feed returned {df.height} rows (previously {prev_rows}); "
                            "suspected schema change, retaining cached data."
                        )
                        logger.warning("Briefing feed %s: %s", fid, msg)
                        prev["error"] = msg
                        prev["last_attempt_at"] = finished_iso
                        feeds_meta[fid] = prev
                        continue
                    _atomic_write_parquet(df, pq_path)
                    try:
                        mtime_ns = pq_path.stat().st_mtime_ns
                        self._mem_cache[fid] = (mtime_ns, df)
                    except OSError:
                        self._mem_cache.pop(fid, None)
                    feeds_meta[fid] = {
                        "fetched_at": finished_iso,
                        "fetched_epoch": finished_epoch if not partial_err else None,
                        "rows": int(df.height),
                        "latest_week": _extract_latest_week(df),
                        "error": partial_err,
                        "version": _spec_version(fid),
                    }
                else:
                    prev["error"] = err or "Unknown error"
                    prev["last_attempt_at"] = finished_iso
                    feeds_meta[fid] = prev

            meta["feeds"] = feeds_meta
            meta["last_refresh_started"] = started_iso
            meta["last_refresh_finished"] = finished_iso
            self._save_meta_unlocked(meta)
            self._last_refresh_finished = finished_iso

        return self.get_status(max_age_hours=max_age_hours)

    def start_refresh(
        self,
        feed_ids: Optional[Sequence[str]] = None,
        force: bool = True,
    ) -> bool:
        """Spawn a non-blocking daemon refresh thread; returns False if already running."""
        requested = list(feed_ids) if feed_ids else list(FEED_SPECS.keys())
        for fid in requested:
            if fid not in FEED_SPECS:
                raise ValueError(f"Unknown briefing feed: {fid}")

        with self._lock:
            if self._refreshing or self._active_refreshes > 0:
                return False
            self._active_refreshes += 1
            self._refreshing = True
            self._last_refresh_started = datetime.now(timezone.utc).isoformat()

        def _worker() -> None:
            try:
                with self._refresh_lock:
                    self._run_refresh_locked(requested, force=force)
            except Exception as exc:
                logger.exception("Unhandled error in background briefing feed refresh: %s", exc)
            finally:
                with self._lock:
                    self._active_refreshes = max(0, self._active_refreshes - 1)
                    self._refreshing = self._active_refreshes > 0
            self._notify_refreshed()

        t = threading.Thread(target=_worker, name="briefing-feed-refresh", daemon=True)
        self._refresh_thread = t
        t.start()
        return True
