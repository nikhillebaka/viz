"""
Unit and integration tests for Place-First Live Briefings (`briefing_feeds.py`,
`briefings.py`, and HTTP briefing API endpoints).
"""

from datetime import date, timedelta
import gzip
import http.client
import json
from pathlib import Path
import shutil
import socketserver
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse

import polars as pl

import conftest  # noqa: F401
from viz.core.briefing_feeds import (
    FEED_SCHEMAS,
    FEED_SPECS,
    US_FIPS_TO_HHS,
    WHO_NH_VACCINE_REFERENCE,
    BriefingFeedStore,
    _iso_yearweek_to_sunday,
    fetch_cdc_nwss,
    fetch_ecdc_erviss,
    fetch_who_flunet,
)
from viz.core.briefings import BriefingBuilder, _resolve_jurisdiction, _weekly_points
from viz.core.catalog import display_model_name, rank_ensemble_candidates
from viz.core.workspace import HubManager
from viz.server import SandboxRequestHandler


def _fixture_router(fail_urls=()):
    """Deterministic in-memory HTTP fixture router covering all 8 external feeds."""

    def _fetch(url: str, _timeout: int) -> bytes:
        for pat in fail_urls:
            if pat in url:
                raise RuntimeError(f"Simulated network failure for {pat}")

        if "atcp-73re.json" in url:
            if "state_territory" not in url:
                # National site-median query: covers only the latest flu week, so the other weeks fall back
                return json.dumps([
                    {"pathogen_target": "Influenza A virus", "week_end": "2026-11-14", "wval": "3.10", "sites": "48"},
                ]).encode("utf-8")
            return json.dumps([
                {"state_territory": "Massachusetts", "pathogen_target": "Influenza A virus", "week_end": "2026-11-14", "wval": "4.20", "sites": "18"},
                {"state_territory": "Massachusetts", "pathogen_target": "Influenza A virus", "week_end": "2026-11-07", "wval": "3.50", "sites": "18"},
                {"state_territory": "Massachusetts", "pathogen_target": "SARS-CoV-2", "week_end": "2026-11-14", "wval": "2.10", "sites": "18"},
                {"state_territory": "California", "pathogen_target": "Influenza A virus", "week_end": "2026-11-14", "wval": "1.80", "sites": "30"},
            ]).encode("utf-8")

        if "5dqz-y4ea.json" in url:
            # Includes stale + newer `as_of` for identical (state, disease, date)
            return json.dumps([
                {"as_of": "2026-11-10T00:00:00.000", "disease": "Influenza", "state": "Massachusetts", "date": "2026-11-17T00:00:00.000", "median": "0.95", "lower": "0.85", "upper": "1.05", "p_growing": "0.30", "category": "Not Changing"},
                {"as_of": "2026-11-17T00:00:00.000", "disease": "Influenza", "state": "Massachusetts", "date": "2026-11-17T00:00:00.000", "median": "1.14", "lower": "1.05", "upper": "1.24", "p_growing": "0.97", "category": "Growing"},
                {"as_of": "2026-11-17T00:00:00.000", "disease": "Influenza", "state": "United States", "date": "2026-11-17T00:00:00.000", "median": "1.09", "lower": "1.03", "upper": "1.16", "p_growing": "0.91", "category": "Growing"},
            ]).encode("utf-8")

        if "vutn-jzwm.json" in url:
            return json.dumps([
                {"week_end": "2026-11-14T00:00:00.000", "pathogen": "Influenza", "geography": "Massachusetts", "percent_visits": "2.4"},
                {"week_end": "2026-11-07T00:00:00.000", "pathogen": "Influenza", "geography": "Massachusetts", "percent_visits": "1.8"},
                {"week_end": "2026-11-14T00:00:00.000", "pathogen": "Influenza", "geography": "United States", "percent_visits": "1.9"},
            ]).encode("utf-8")

        if "seuz-s2cv.json" in url:
            return json.dumps([
                {"week_end": "2026-11-14T00:00:00.000", "pathogen": "COVID-19", "percent_test_positivity": "4.6"},
                {"week_end": "2026-11-07T00:00:00.000", "pathogen": "COVID-19", "percent_test_positivity": "4.9"},
            ]).encode("utf-8")

        if "fluview_clinical" in url:
            return json.dumps({
                "result": 1,
                "epidata": [
                    {"release_date": "2026-11-20", "region": "nat", "epiweek": 202645, "total_specimens": 50000, "total_a": 900, "total_b": 100, "percent_positive": 2.0, "percent_a": 1.8, "percent_b": 0.2},
                    {"release_date": "2026-11-20", "region": "hhs1", "epiweek": 202645, "total_specimens": 4000, "total_a": 120, "total_b": 20, "percent_positive": 3.5, "percent_a": 3.0, "percent_b": 0.5},
                ],
            }).encode("utf-8")

        if "VIW_FNT" in url:
            return json.dumps({
                "value": [
                    {"ISO2": "US", "COUNTRY_AREA_TERRITORY": "United States of America", "WHOREGION": "AMR", "ISO_WEEKSTARTDATE": "2026-11-09", "SPEC_PROCESSED_NB": 12000, "AH1N12009": 40, "AH3": 160, "ANOTSUBTYPED": 50, "INF_A": 250, "INF_B": 30, "INF_ALL": 280, "RSV": 40, "RSV_PROCESSED": 500},
                    {"ISO2": "PL", "COUNTRY_AREA_TERRITORY": "Poland", "WHOREGION": "EUR", "ISO_WEEKSTARTDATE": "2026-11-09", "SPEC_PROCESSED_NB": 600, "AH1N12009": 12, "AH3": 18, "ANOTSUBTYPED": 4, "INF_A": 34, "INF_B": 6, "INF_ALL": 40, "RSV": 15, "RSV_PROCESSED": 200},
                    # Netherlands, as WHO publishes it: non-sentinel labs report positives with no tested count,
                    # sentinel labs report both. Summing both made positivity 940%.
                    {"ISO2": "NL", "COUNTRY_AREA_TERRITORY": "Netherlands", "WHOREGION": "EUR", "ISO_WEEKSTARTDATE": "2026-11-09", "ORIGIN_SOURCE": "NONSENTINEL", "SPEC_PROCESSED_NB": None, "AH1N12009": None, "AH3": None, "ANOTSUBTYPED": 614, "INF_A": 614, "INF_B": 4, "INF_ALL": 618, "RSV": 104, "RSV_PROCESSED": None},
                    {"ISO2": "NL", "COUNTRY_AREA_TERRITORY": "Netherlands", "WHOREGION": "EUR", "ISO_WEEKSTARTDATE": "2026-11-09", "ORIGIN_SOURCE": "SENTINEL", "SPEC_PROCESSED_NB": 68, "AH1N12009": 9, "AH3": 13, "ANOTSUBTYPED": None, "INF_A": 22, "INF_B": None, "INF_ALL": 22, "RSV": 1, "RSV_PROCESSED": 68},
                    # An internally inconsistent report (more positives than tested) never counts toward positivity
                    {"ISO2": "NL", "COUNTRY_AREA_TERRITORY": "Netherlands", "WHOREGION": "EUR", "ISO_WEEKSTARTDATE": "2026-11-09", "ORIGIN_SOURCE": "NOTDEFINED", "SPEC_PROCESSED_NB": 5, "AH1N12009": None, "AH3": None, "ANOTSUBTYPED": 9, "INF_A": 9, "INF_B": None, "INF_ALL": 9, "RSV": None, "RSV_PROCESSED": None},
                ],
            }).encode("utf-8")

        if "api.ukhsa-dashboard.data.gov.uk" in url and "/metrics/" in url:
            path = urllib.parse.unquote(url.split("?", 1)[0])
            metric, geo = path.rsplit("/metrics/", 1)[1], path.split("/geographies/", 1)[1].split("/", 1)[0]
            resp_metrics = ("influenza_testing_positivityByWeek", "RSV_testing_positivityByWeek", "COVID-19_testing_positivity7DayRolling")
            if not (geo == "England" and metric in resp_metrics):  # ukhsa_more; England's flu/RSV/COVID positivity is ukhsa_resp
                code = {"England": "E92000001", "London": "E45000001"}.get(geo, "E45000099")

                def row(date, value, age="all", sex="all", stratum="default", delay=False):
                    return {"metric": metric, "geography": geo, "geography_code": code, "date": date, "metric_value": value,
                            "age": age, "sex": sex, "stratum": stratum, "in_reporting_delay_period": delay}

                page2 = "page=2" in url
                rows, nxt = [], None
                if metric == "hMPV_testing_positivityByWeek" and geo == "England":
                    rows, nxt = ([row("2026-11-30", 6.1)], None) if page2 else ([row("2026-11-23", 5.0)], url + "&page=2")
                elif metric == "influenza_healthcare_hospitalAdmissionRateByWeek" and geo == "London":
                    rows = [row("2026-11-30", 4.2), row("2026-11-30", 1.1, age="00-04"), row("2026-11-30", 30.0, age="85+"),
                            row("2026-11-30", 29.0, age="85"),  # UKHSA's duplicate top band: "85+" wins
                            row("2026-11-30", 9.0, sex="f")]  # one sex only: left out
                elif metric == "measles_cases_casesByOnsetWeek" and geo == "England":
                    rows = [row("2026-11-30", 12.0, delay=True), row("2026-11-23", 20.0), row("2026-11-23", None)]
                elif metric == "COVID-19_deaths_ONSRegByWeek":
                    rows = [row("2026-11-27", 80.0)]  # a Friday: the registration week's last day
                return json.dumps({"count": len(rows), "next": nxt, "results": rows}).encode("utf-8")
            return json.dumps({
                "results": [
                    {"geography": "England", "date": "2026-11-09", "metric_value": 5.4},
                    {"geography": "England", "date": "2026-11-02", "metric_value": 4.2},
                ]
            }).encode("utf-8")

        if "seasonal-flu_h3n2_ha_2y.json" in url:
            return json.dumps({
                "tree": {
                    "name": "root",
                    "children": [
                        {"name": "tip_na_1", "node_attrs": {"region": {"value": "North America"}, "subclade": {"value": "J.2"}}},
                        {"name": "tip_na_2", "node_attrs": {"region": {"value": "North America"}, "subclade": {"value": "J.2.2"}}},
                        {"name": "tip_eu_1", "node_attrs": {"region": {"value": "Europe"}, "subclade": {"value": "J.2"}}},
                    ],
                }
            }).encode("utf-8")

        if "seasonal-flu_h3n2_ha_2y_tip-frequencies.json" in url:
            return json.dumps({
                "pivots": [2026.75, 2026.85],
                "tip_na_1": {"frequencies": [0.3, 0.2]},
                "tip_na_2": {"frequencies": [0.1, 0.3]},
                "tip_eu_1": {"frequencies": [0.4, 0.4]},
            }).encode("utf-8")

        if "seasonal-flu_h1n1pdm_ha_2y.json" in url:
            return gzip.compress(json.dumps({
                "tree": {
                    "name": "root",
                    "children": [
                        {"name": "tip_h1_na", "node_attrs": {"region": {"value": "North America"}, "clade_membership": {"value": "5a.2a.1"}}},
                    ],
                }
            }).encode("utf-8"))

        if "seasonal-flu_h1n1pdm_ha_2y_tip-frequencies.json" in url:
            return json.dumps({
                "pivots": [2026.75, 2026.85],
                "tip_h1_na": {"frequencies": [0.5, 0.6]},
            }).encode("utf-8")

        if "ncov_open_north-america_6m.json" in url or "ncov_open_europe_6m.json" in url:
            reg = "North America" if "north-america" in url else "Europe"
            clade = "XFG" if reg == "North America" else "LP.8.1"
            return json.dumps({
                "tree": {
                    "name": "root",
                    "children": [
                        {"name": "cov_tip_1", "node_attrs": {"region": {"value": reg}, "clade_membership": {"value": clade}}},
                    ],
                }
            }).encode("utf-8")

        if "ncov_open_north-america_6m_tip-frequencies.json" in url or "ncov_open_europe_6m_tip-frequencies.json" in url:
            return json.dumps({
                "pivots": [2026.75, 2026.85],
                "cov_tip_1": {"frequencies": [0.7, 0.85]},
            }).encode("utf-8")

        if "sentinelTestsDetectionsPositivity.csv" in url:
            return (
                "survtype,countryname,yearweek,pathogen,pathogentype,pathogensubtype,indicator,age,value\n"
                "primary care sentinel,Poland,2026-W45,Influenza,Influenza,total,positivity,total,6.0\n"
                "primary care sentinel,Poland,2026-W46,Influenza,Influenza,total,positivity,total,7.5\n"
                "primary care sentinel,Poland,2026-W46,Influenza,Influenza,total,positivity,0-4,25.0\n"
                "primary care sentinel,EU/EEA,2026-W45,SARS-CoV-2,SARS-CoV-2,SARS-CoV-2,positivity,total,4.0\n"
                "primary care sentinel,EU/EEA,2026-W46,SARS-CoV-2,SARS-CoV-2,SARS-CoV-2,positivity,total,5.2\n"
            ).encode("utf-8")

        if "ILIARIRates.csv" in url:
            return (
                "survtype,countryname,yearweek,indicator,age,value\n"
                "primary care syndromic,Poland,2026-W45,ILIconsultationrate,total,272.3\n"
                "primary care syndromic,Poland,2026-W46,ILIconsultationrate,total,288.1\n"
                "primary care syndromic,Germany,2026-W46,ARIconsultationrate,total,1324.9\n"
            ).encode("utf-8")

        if "SARIRates.csv" in url:
            return (
                "survtype,countryname,yearweek,indicator,age,value\n"
                "SARI syndromic,Germany,2026-W46,SARIrate,total,8.6\n"
            ).encode("utf-8")

        if "drc_ebola_cases_consolidated.csv" in url:
            return (
                "location_country,location_level,location_name,location_name_source,location_code,location_code_type,reference_date,measure,case_classification,time_period,value,unit,source\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-08-04,cases,suspected,cumulative,1077,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-07-11,deaths,suspected,cumulative,246,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-10-30,cases,confirmed,cumulative,10900,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-10-30,deaths,confirmed,cumulative,5350,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-06,cases,confirmed,cumulative,11150,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-06,deaths,confirmed,cumulative,5480,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-13,cases,confirmed,cumulative,11420,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-13,deaths,confirmed,cumulative,5620,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-20,cases,confirmed,cumulative,11762,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-20,cases,confirmed,daily,99,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-02-30,cases,confirmed,cumulative,88888,count,INRB-UMIE\n"
                "COD,0,République démocratique du Congo,DRC,COD,iso3,2026-11-20,deaths,confirmed,cumulative,5775,count,INRB-UMIE\n"
                "COD,3,Bunia,Bunia,CD540202,pcode,2026-11-06,cases,confirmed,cumulative,2000,count,INRB-UMIE\n"
                "COD,3,Bunia,Bunia,CD540202,pcode,2026-11-20,cases,confirmed,cumulative,2141,count,INRB-UMIE\n"
                "COD,3,Bunia,Bunia,CD540202,pcode,2026-11-20,deaths,confirmed,cumulative,1050,count,INRB-UMIE\n"
                "COD,3,Beni,Beni,CD610901,pcode,2026-11-06,cases,confirmed,cumulative,920,count,INRB-UMIE\n"
                "COD,3,Beni,Beni,CD610901,pcode,2026-11-20,cases,confirmed,cumulative,966,count,INRB-UMIE\n"
                "COD,3,Beni,Beni,CD610901,pcode,2026-11-20,deaths,confirmed,cumulative,455,count,INRB-UMIE\n"
            ).encode("utf-8")

        if "diseaseoutbreaknews" in url:
            return json.dumps({
                "value": [
                    {
                        "DonId": "2026-DON630",
                        "UrlName": "2026-DON630",
                        "Title": "Ebola disease caused by Bundibugyo virus - Democratic Republic of the Congo, Kenya and Nigeria",
                        "PublicationDate": "2026-11-20T22:38:46Z",
                        "Overview": "<p>Cases reported across five&nbsp;countries since 15 May 2026.</p>",
                        "Summary": "<p>Additional confirmed cases and deaths occurred in Ituri and North Kivu.</p>",
                        "Epidemiology": "<p>Bundibugyo virus disease (BVD) is caused by Orthoebolavirus bundibugyoense.</p>",
                        "Assessment": "<p>On 17 November 2026, WHO reassessed national and regional risk.</p>",
                        "Response": "<p>Ministry of Health and WHO partners continue field surveillance.</p>",
                        "Advice": "<p>WHO recommends strengthening cross-border screening and IPC.</p>",
                    },
                    {
                        "DonId": "2026-DON625",
                        "UrlName": "2026-DON625",
                        "Title": "Ebola disease caused by Bundibugyo virus, DRC",
                        "PublicationDate": "2026-11-06T17:00:00Z",
                        "Overview": "<p>Prior situation report.</p>",
                        "Summary": "<p>Geographic expansion documented across eastern DRC.</p>",
                        "Epidemiology": "",
                        "Assessment": "<p>Risk remains elevated nationally.</p>",
                        "Response": "",
                        "Advice": "",
                    },
                ]
            }).encode("utf-8")

        if "weekly-reporting-delays-by-province.csv" in url:
            rows = ["week_ending,location_name,days_sym_to_report,as_of"]
            # Stale as_of should be superseded by 2026-11-22 per location
            rows.append("2026-11-14,Ituri,25,2026-11-15")
            for _ in range(30):
                rows.extend([
                    "2026-11-14,Ituri,4,2026-11-22",
                    "2026-11-14,Ituri,6,2026-11-22",
                    "2026-11-14,Nord Kivu,8,2026-11-22",
                ])
            rows.extend([
                "2026-11-21,Ituri,2,2026-11-22",
                "2026-11-21,Nord Kivu,3,2026-11-22",
            ])
            return ("\n".join(rows) + "\n").encode("utf-8")

        if "VIW_FID_EPI" in url:
            fr = {"COUNTRY_CODE": "FRA", "COUNTRY_AREA_TERRITORY": "France", "WHOREGION": "EUR", "ISO_WEEKSTARTDATE": "2026-11-23"}
            return json.dumps({"value": [
                # "All" and "ALL" both for one week: merged, each field from whichever has it
                {**fr, "AGEGROUP_CODE": "All", "ILI_CASE": 900, "ILI_POP_COV": 60000000, "INTENSITY": 2, "TREND": 3, "GEOSPREAD": 0},
                {**fr, "AGEGROUP_CODE": "ALL", "SARI_CASE": 120, "SARI_INPATIENTS": 3000, "SARI_DEATHS": 4, "IMPACT": 1},
                {**fr, "AGEGROUP_CODE": "0TO4", "ILI_CASE": 200, "ILI_POP_COV": 3000000},
                {**fr, "AGEGROUP_CODE": "65TO", "SARI_CASE": 70, "SARI_INPATIENTS": 900},
                # WHO's own code for England
                {"COUNTRY_CODE": "X09", "COUNTRY_AREA_TERRITORY": "United Kingdom, England", "WHOREGION": "EUR",
                 "ISO_WEEKSTARTDATE": "2026-11-23", "AGEGROUP_CODE": "ALL", "ILI_CASE": 300, "ILI_OUTPATIENTS": 30000},
            ]}).encode("utf-8")

        if "V_DENGUE_GLOBAL_VALIDATED_PUBLIC" in url:
            br = {"ISO3": "BRA", "COUNTRY": "Brazil", "WHO_REGION": "AMR", "POPULATION": 213000000}
            return json.dumps({"value": [
                {**br, "START_DATE": "2026-10-25", "DATE_TYPE": "epiweek", "CASES": 11923, "CONFIRMED_CASES": 1243, "SEVERE_CASES": 3, "DEATHS": 0},
                {**br, "START_DATE": "2026-11-01", "DATE_TYPE": "epiweek", "CASES": 5642, "CONFIRMED_CASES": 466, "SEVERE_CASES": 1, "DEATHS": 2},
                {**br, "START_DATE": "2026-11-01", "DATE_TYPE": "epiweek", "CASES": 5000},  # duplicate period: the fuller report wins
                {**br, "START_DATE": "2029-06-03", "DATE_TYPE": "epiweek", "CASES": 7},  # dated years ahead: dropped
                {"ISO3": "IND", "COUNTRY": "India", "WHO_REGION": "SEAR", "START_DATE": "2026-02-01", "DATE_TYPE": "month",
                 "CASES": 4000, "CONFIRMED_CASES": 0, "SEVERE_CASES": 0, "DEATHS": 0, "POPULATION": None},
            ]}).encode("utf-8")

        if "raw.githubusercontent.com/robert-koch-institut" in url:
            if "ARE-Konsultationsinzidenz" in url:
                return ("Saison\tKalenderwoche\tBundesland\tBundesland_ID\tAltersgruppe\tARE_Konsultationsinzidenz\n"
                        "2026/27\t2026-W48\tBundesweit\t0\t00+\t1450\n"
                        "2026/27\t2026-W48\tBayern\t9\t0-4\t3900\n").encode("utf-8")
            head = "\ufeffMeldewoche\tRegion\tRegion_Id\tAltersgruppe\tFallzahl\tInzidenz\n"
            if "Influenzafaelle" in url:
                return (head + "2026-W48\tDeutschland\t00\t00+\t2400\t2.88\n"
                        "2026-W48\tBayern\t09\t00+\t510\t3.86\n"
                        "2026-W48\tBayern\t09\tUnbekannt\t3\t\n").encode("utf-8")
            return (head + "2026-W48\tDeutschland\t00\t00-04\t800\t20.1\n").encode("utf-8")

        if "x9gk-5huc" in url:
            if "count" in urllib.parse.unquote_plus(url):
                return json.dumps([{"n": "9"}]).encode("utf-8")
            return ("states,year,week,label,m1,m1_flag\n"
                    "U.S. Residents,2026,47,Pertussis,410,\n"
                    "Massachusetts,2026,47,Pertussis,12,\n"
                    "NEW YORK,2026,47,Pertussis,9,\n"  # NNDSS's "New York" leaves out the city
                    "New York City,2026,47,Pertussis,6,\n"
                    "U.S. Virgin Islands,2026,47,Pertussis,,-\n"  # "-": no reported cases, i.e. 0
                    "Massachusetts,2026,47,Measles, Indigenous,2,\n".replace("Measles, Indigenous", '"Measles, Indigenous"') +
                    "Georgia,2026,47,\"Hepatitis B, acute, Confirmed\",3,\n"
                    "Massachusetts,2026,46,Pertussis,15,\n"
                    "Massachusetts,2026,47,Brand-new condition,1,\n").encode("utf-8")

        if "404-table-web-epi-curve-data.xlsx" in url:
            return _measles_workbook([
                ["Region", "Country", "ISO3", "Year", "Month", "Measles \nsuspect", "Measles \nclinical", "Measles \nepi-linked",
                 "Measles \nlab-confirmed", "Measles \ntotal", "Rubella \nclinical", "Rubella \nepi-linked", "Rubella \nlab-confirmed",
                 "Rubella\nTotal", "Discarded"],
                ["EMR", "Afghanistan", "AFG", "2026", "10", "900", "200", "50", "150", "400", "0", "0", "15", "15", "500"],
                ["EMR", "Afghanistan", "AFG", "2026", "11", "800", "100", "20", "80", "200", "0", "0", "1", "1", "600"],
                ["EUR", "Romania", "ROU", "2026", "11", "40", "", "", "30", "30", "", "", "", "", "10"],
            ])

        if "apisidra.ibge.gov.br" in url:
            return json.dumps([
                {"V": "Valor", "D1C": "Município (Código)", "D1N": "Município"},
                {"V": "1140066", "D1C": "3509502", "D1N": "Campinas - SP", "D3N": "2026"},
                {"V": "22724", "D1C": "1100015", "D1N": "Alta Floresta D'Oeste - RO", "D3N": "2026"},  # under the cut-off
            ]).encode("utf-8")

        if "info.dengue.mat.br/api/alertcity" in url:
            head = "data_iniSE,SE,casos_est,casos_est_min,casos_est_max,casos,p_rt1,p_inc100k,Localidade_id,nivel,id,versao_modelo,municipio_nome,Rt,pop\n"
            if "disease=dengue" in url:
                return (head + "2026-11-22,202647,515.0,479,564,428,0.98,45.2,0,4,1,2026-12-09,Campinas,1.15,1140066\n"
                        "2026-11-15,202646,300.0,300,300,300,0.6,26.3,0,3,2,2026-12-09,Campinas,0.0,1140066\n").encode("utf-8")
            return (head + "2026-11-22,202647,4.0,1,9,3,0.2,0.3,0,1,3,2026-12-09,Campinas,0.0,1140066\n").encode("utf-8")

        if "data.cdc.gov/resource/" in url and any(k in url for k in ("ua7e-t2fy", "kvib-3txy", "akvg-8vrb", "mtpu-urpp", "xpxn-rzgz",
                                                                      "r8kw-7aab", "vh55-3he6")):
            ds = url.split("/resource/", 1)[1][:9]
            body = {
                "ua7e-t2fy": ("weekendingdate,jurisdiction,totalconfflunewadm,numconfflunewadmped0to4,pctconffluinptbeds,totalconfc19icupats\n"
                              "2026-12-05T00:00:00.000,USA,9000.0,700.0,3.1,1200.0\n"
                              "2026-12-05T00:00:00.000,MA,294.0,20.0,2.51,40.0\n"
                              "2026-11-28T00:00:00.000,MA,202.0,,2.0,38.0\n"  # an empty cell is no report
                              "2026-12-05T00:00:00.000,Region 1,610.0,41.0,2.7,90.0\n"),
                "kvib-3txy": ("surveillance_network,state,date,age_category,rate_type,estimate\n"
                              "FluSurv-NET,Overall,2026-12-05T00:00:00.000,Overall,Observed,2.4\n"
                              "FluSurv-NET,Overall,2026-12-05T00:00:00.000,Overall,Age-Adjusted,2.6\n"  # observed rates only
                              "COVID-NET,California,2026-12-05T00:00:00.000,0-<1 yr,Observed,5.5\n"
                              "RSV-NET,New York,2026-12-05T00:00:00.000,65+ yr,Observed,3.0\n"
                              "Combined,Overall,2026-12-05T00:00:00.000,Pediatrics,Observed,4.1\n"
                              "RSV-NET,New York,2026-12-05T00:00:00.000,Unknown,Observed,1.0\n"),
                "akvg-8vrb": ("state_territory,site,sample_collect_date,pcr_target,pcr_target_detect\n"
                              "tx,1,2026-11-30T00:00:00.000,mev_wt,no\n"
                              "tx,1,2026-12-02T00:00:00.000,mev_wt,yes\n"  # a site counts once a week, detected if any sample was
                              "tx,2,2026-12-01T00:00:00.000,mev_wt,no\n"
                              "ma,3,2026-12-03T00:00:00.000,mev_wt,no\n"),
                "mtpu-urpp": ("state_territory,site,sample_collect_date,pcr_target,pcr_target_detect\n"
                              "ca,9,2026-12-01T00:00:00.000,fluav a h5,yes\n"),
                "xpxn-rzgz": ("state_territory,site,sample_collect_date,pcr_target,pcr_target_detect\n"
                              "ca,9,2026-12-01T00:00:00.000,hmpxv clade i,yes\n"
                              "ca,9,2026-12-01T00:00:00.000,nvo,yes\n"),  # an untracked target is left out
                "r8kw-7aab": ("data_as_of,week_ending_date,state,covid_19_deaths,influenza_deaths,pneumonia_deaths,total_deaths\n"
                              "2026-12-10T00:00:00.000,2026-12-05T00:00:00.000,United States,500,300,2000,40000\n"
                              "2026-12-10T00:00:00.000,2026-12-05T00:00:00.000,Massachusetts,,14,38,708\n"  # 1-9: suppressed
                              "2026-12-10T00:00:00.000,2026-09-05T00:00:00.000,New York,20,,40,2500\n"
                              "2026-12-10T00:00:00.000,2026-09-05T00:00:00.000,New York City,15,,30,1000\n"),
                "vh55-3he6": ("geography,year_season,month,dimension,coverage_estimate,_95_ci,population_sample_size\n"
                              "Massachusetts,2025-26,11,>=6 Months,45.1,43.0 to 47.2,8000\n"
                              "Massachusetts,2025-26,1,18-49 Years,30.2,27.9 to 32.5,2100\n"  # January: the season's second year
                              "Massachusetts,2025-26,1,18-49 Years at High Risk,35.0,30.0 to 40.0,500\n"  # risk groups: left out
                              "NY-City of New York,2025-26,11,>=6 Months,40.0,37.0 to 43.0,3000\n"
                              "NY-Rest of state,2025-26,11,>=6 Months,44.0,41.0 to 47.0,3000\n"  # a remainder area: left out
                              "Region 1,2025-26,11,>=65 Years,70.5,68.0 to 73.0,4000\n"
                              "United States,2025-26,11,>=6 Months,42.0,41.6 to 42.4,90000\n"
                              "Texas,2025-26,12,6 Months - 17 Years,NR,NR,NR\n"),  # not reported
            }[ds]
            if "count" in urllib.parse.unquote_plus(url):
                return json.dumps([{"n": str(body.count("\n") - 1)}]).encode("utf-8")
            return body.encode("utf-8")

        if "ghoapi.azureedge.net/api/" in url:
            code = url.split("/api/", 1)[1].split("?", 1)[0]
            rows = {
                "WHS3_62": [{"SpatialDimType": "COUNTRY", "SpatialDim": "NGA", "TimeDim": 2024, "NumericValue": 1000.0},
                            {"SpatialDimType": "REGION", "SpatialDim": "AFR", "TimeDim": 2024, "NumericValue": 5000.0},
                            {"SpatialDimType": "COUNTRY", "SpatialDim": "NGA", "TimeDim": 2024, "Dim1": "SEX_FMLE", "NumericValue": 1.0}],
                "WHS4_100": [{"SpatialDimType": "COUNTRY", "SpatialDim": "IND", "TimeDim": 2024, "NumericValue": 93.0}],
                "MDG_0000000020": [{"SpatialDimType": "COUNTRY", "SpatialDim": "ZAF", "TimeDim": 2024, "NumericValue": 427.0,
                                    "Low": 300.0, "High": 570.0}],
            }.get(code, [])
            return json.dumps({"value": rows}).encode("utf-8")

        if "WHO-COVID-19-global-data.csv" in url:
            return ("\ufeffDate_reported,Country_code,Country,WHO_region,New_cases,Cumulative_cases,New_deaths,Cumulative_deaths\n"
                    "2026-11-15,JP,Japan,WPRO,4000,1000,12,100\n"
                    "2026-11-22,JP,Japan,WPRO,4500,5500,,100\n"  # deaths not reported that week
                    "2026-11-22,XX,Unknown,OTHER,,0,,0\n").encode("utf-8")

        if "sentiweb.fr/datasets/all/inc-" in url:
            ind = url.rsplit("inc-", 1)[1].split("-", 1)[0]
            head = '# {"source":"r&#233;seau Sentinelles"}\nweek,indicator,inc,inc_low,inc_up,inc100,inc100_low,inc100_up,geo_insee,geo_name\n'
            if url.endswith("-PAY.csv"):
                return (head + f"202649,{ind},227226,212000,242000,317,296,338,FR,France\n").encode("utf-8")
            return (head + f"202649,{ind},5544,3644,7444,282,185,379,42,ALSACE\n"
                    f"202649,{ind},14000,11000,17000,120,90,150,11,ILE-DE-FRANCE\n").encode("utf-8")

        if "idd.bag.admin.ch/api/v1/export/latest/" in url:
            name = url.split("/latest/", 1)[1].split("/", 1)[0]
            head = "valueCategory,temporal,temporal_type,georegion,georegion_type,agegroup,sex,type,value,incValue,prctConsultations,dataComplete\n"
            rows = {
                "INFLUENZA_oblig": ("cases,2026-W49,iso_week,CH,country,all,all,all,1200,13.4,NA,TRUE\n"
                                    "cases,2026-W49,iso_week,ZH,canton,all,all,all,300,19.1,NA,FALSE\n"
                                    "cases,2026-W49,iso_week,CHFL,CHFL,all,all,all,1210,13.5,NA,TRUE\n"  # Swiss total exists: dropped
                                    "cases,2026-W49,iso_week,CH,country,all,all,A,1000,11.2,NA,TRUE\n"
                                    "cases,2026-W49,iso_week,CH,country,all,female,all,600,13.0,NA,TRUE\n"  # one sex only: dropped
                                    "cases,2026-M11,month,CH,country,all,all,all,4000,44.0,NA,TRUE\n"  # monthly beside weekly: dropped
                                    "median_value_10y,2026-W49,iso_week,CH,country,all,all,all,900,NA,NA,TRUE\n"),
                "MEASLES_oblig": "cases,2026-M10,month,CHFL,CHFL,all,all,all,3,0.03,NA,NA\ncases,2025,year,CH,country,all,all,all,40,0.4,NA,NA\n",
                "INFLUENZA_sentinella": ("consultations,2026-W49,week,CH,country,all,all,all,6479,70.99,1.16,TRUE\n"
                                         "consultations,2026-W49,week,region_1,sentinella_region,0 - 4,all,all,300,90.5,2.0,TRUE\n"),
            }.get(name)
            if name == "HIV_oblig":
                raise RuntimeError("Simulated 404")  # one missing export is tolerated
            return (head + (rows or "")).encode("utf-8")

        if "chp.gov.hk/files/misc/flux_data.csv" in url:
            return ("\ufeffYear,Week,From,To,ILI_FMC,ILI_PMP,H1,H3,B,AandB,H1_proportion,AandB_proportion,Adm_0_5,Adm_All,SevereCase_65_higher\n"
                    "2026,48,22/11/2026,28/11/2026,8.5,48.2,451,10,8,519,0.0484,0.0557,1.177,0.26,15\n"
                    "2026,49,29/11/2026,05/12/2026,10,25.3,509,11,12,589,0.0503,0.0581,1.087,0.349,\n").encode("utf-8")

        if "chp.gov.hk/files/misc/nid" in url:
            y = int(url.rsplit("/nid", 1)[1][:4])
            if y < date.today().year - 1:
                raise RuntimeError("Simulated 404")  # a missing old year is tolerated
            return ("Disease,Jan,Feb,Mar,Apr,May,Jun,Jul,Aug,Sep,Oct,Nov,Dec,Total\n"
                    "Dengue fever,3,1,0,0,2,5,9,12,30,22,,,84\n"
                    "Scarlet fever,90,80,70,60,50,40,30,20,10,15,,,465\n"
                    "Typhus and other rickettsial diseases - Scrub typhus,0,0,1,2,3,4,5,6,5,4,,,30\n"
                    "Rubella and congenital rubella syndrome - Congenital rubella syndrome,0,0,0,0,0,0,0,0,0,1,,,1\n"
                    "Food poisoning - Outbreaks,5,4,3,2,1,0,1,2,3,4,,,25\n"
                    "Total (persons affected in Food poisoning outbreaks were excluded in the monthly total and grand total),93,81,71,62,55,49,45,40,45,42,,,583\n"
                    ).encode("utf-8")

        if "opendata.nhs.scot/api/3/action/package_show" in url:
            from viz.core.briefing_feeds import PHS_RESOURCES
            return json.dumps({"result": {"resources": [{"id": rid, "url": f"https://www.opendata.nhs.scot/fixture/{rid}.csv"}
                                                        for rid in PHS_RESOURCES]}}).encode("utf-8")

        if "opendata.nhs.scot/fixture/" in url:
            from viz.core.briefing_feeds import PHS_RESOURCES
            ds, part = PHS_RESOURCES[url.rsplit("/", 1)[1][:-4]]
            wk = "2026/27,2026,48,20261123,20261129"
            body = {
                ("cases", "scotland"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,NumberCasesPerWeek,RateCasesPerWeek,Population\n"
                                        f"{wk},S92000003,HMPV,120,2.2,5490000\n{wk},S92000003,Mycoplasma pneumoniae,40,0.7,5490000\n"),
                ("cases", "board"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Pathogen,HBcode,HBName,HBQF,NumberCasesPerWeek,RateCasesPerWeek,Population\n"
                                     f"{wk},Influenza (All),S08000024,NHS Lothian,,300,32.1,935000\n"
                                     f"{wk},Influenza (All),S92000003,Scotland,d,1500,27.3,5490000\n"),  # Scotland again: left out
                ("admissions", "scotland"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,NumberAdmissionsPerWeek,RateAdmissionsPerWeek,Population\n"
                                             f"{wk},S92000003,RSV,90,1.6,5490000\n"),
                ("admissions", "board"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Pathogen,HBName,HBcode,HBQF,NumberAdmissionsPerWeek,RateAdmissionsPerWeek,Population\n"
                                          f"{wk},RSV,NHS Greater Glasgow and Clyde,S08000031,,30,2.5,1200000\n"),
                ("admissions", "age"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,AgeGroup,AgeGroupQF,Sex,SexQF,NumberAdmissionsPerWeek,RateAdmissionsPerWeek,Population\n"
                                        f"{wk},S92000003,RSV,<1,,Total,,25,55.0,45000\n{wk},S92000003,RSV,<1,,Female,,12,54.0,22000\n"),
                ("positivity", "scotland"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,PositiveCount,TotalSamples,PositivityPercentage\n"
                                             f"{wk},S92000003,Influenza (All),400,4000,10.0\n"),
                ("positivity", "age"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,AgeGroup,AgeGroupQF,PositiveCount,TotalSamples,PositivityPercentage\n"
                                        f"{wk},S92000003,Influenza (All),75 and over,,50,800,6.3\n"),
                ("icu", "scotland"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,HBcode,Pathogen,NumberAdmissionsPerWeek\n"
                                      f"{wk},S92000003,Influenza (All),46\n{wk},S92000003,Other pathogens,5\n"),
                ("beds", "scotland"): "Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Country,Pathogen,SevenDayAverageInpatients\n"
                                      f"{wk},S92000003,COVID-19,210\n",
                ("beds", "board"): ("Season,ISOyear,ISOweek,WeekBeginning,WeekEnding,Pathogen,HBName,HBcode,HBQF,SevenDayAverageInpatients\n"
                                    f"{wk},COVID-19,Golden Jubilee National Hospital,SB0801,,0\n"),  # not a board: left out
            }[(ds, part)]
            return body.encode("utf-8")

        if "id-info.jihs.go.jp/en/surveillance/idwr/rapid/" in url:
            y, w, name = url.rsplit("/rapid/", 1)[1].split("/")
            wk = int(w)
            title = f'"{wk}th week, {y}",,,,,,"Data collected as of the Wednesday after"\n,,,,,,\n'
            if name.startswith("teitenari"):
                return (f'"Provisional reported cases & cases per sentinel of sentinel reporting diseases by prefecture,  Japan",,,,,,\n{title}'
                        "Prefecture,Acute respiratory infection,,,,,\n,Current week,per sentinel,,,,\n"
                        f"Total No.,248095,66.66,,,,\nHokkaido,11948,72.85,,,,\n").encode("utf-8")
            if name.startswith("teiten"):
                return (f'"Table 2. Provisional reported cases & cases per sentinel",,,,,,\n{title}'
                        'Prefecture,Influenza(excld. avian influenza and pandemic influenza),,"Hand, foot and mouth disease",,Herpangina,,\n'
                        ",Current week,per sentinel,Current week,per sentinel,Current week,per sentinel,\n"
                        f"Total No.,{58000 + wk},15.74,731,0.32,0,0\nHokkaido,5104,30.93,-,-,0,0\nTokyo,4000,9.5,12,0.05,0,0\n").encode("utf-8")
            if name.startswith("zensu"):
                return (f"Table 1. Provisional cases of notifiable diseases by prefecture in Japan,,,,,,\n{title}"
                        "Prefecture,Ebola hemorrhagic fever,,Severe Fever with Thrombocytopenia Syndrome(SFTS),,Unknown new disease,,\n"
                        f",Current week,Cum {y},Current week,Cum {y},Current week,Cum {y},\n"
                        "Total No.,0,0,3,120,1,1\nHokkaido,0,0,0,0,0,0\nTokyo,0,0,1,9,1,1\n").encode("utf-8")

        if "health-infobase.canada.ca" in url and "RVD_WeeklyData" in url:
            return ("region,province,week,weekorder,year,date,virus,tests,detections,percentpositive\n"
                    "Prairies,Alberta,48,14,2026,2026-12-05,SARS-CoV-2,4000,120,3.0\n"
                    "Prairies,Prairies,48,14,2026,2026-12-05,Influenza A,9000,900,10.0\n"
                    "Canada,Canada,48,14,2026,2026-12-05,RSV,30000,1500,5.0\n"
                    "Territories,Nunavut,48,14,2026,2026-12-05,RSV,N/A,N/A,N/A\n").encode("utf-8")

        raise RuntimeError(f"Unexpected fixture URL: {url}")

    return _fetch


def _measles_workbook(rows):
    """A minimal .xlsx with a "Read Me" sheet and a "WEB" sheet of inline strings, as WHO's workbook is laid out."""
    import io
    import zipfile
    from xml.sax.saxutils import escape

    def sheet(rs):
        out = []
        for i, r in enumerate(rs, 1):
            cells = "".join(f'<c r="{chr(65 + j)}{i}" t="inlineStr"><is><t>{escape(v)}</t></is></c>' for j, v in enumerate(r) if v != "")
            out.append(f'<row r="{i}">{cells}</row>')
        return ('<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheetData>'
                + "".join(out) + "</sheetData></worksheet>")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
                   'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
                   '<sheet name="Read Me" sheetId="1" r:id="rId1"/><sheet name="WEB" sheetId="2" r:id="rId2"/></sheets></workbook>')
        z.writestr("xl/_rels/workbook.xml.rels", '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Target="worksheets/sheet2.xml"/>'
                   '</Relationships>')
        z.writestr("xl/worksheets/sheet1.xml", sheet([["Provisional data"]]))
        z.writestr("xl/worksheets/sheet2.xml", sheet(rows))
    return buf.getvalue()


def _build_us_and_eu_workspace(root: Path, data_dir: Path) -> HubManager:
    """Create minimal US Flu + MA MetroCast HSA hub and EU Poland hub in isolated temp dirs."""
    us_hub = root / "us_flu_hub"
    (us_hub / "hub-config").mkdir(parents=True, exist_ok=True)
    (us_hub / "auxiliary-data").mkdir(parents=True, exist_ok=True)
    (us_hub / "target-data").mkdir(parents=True, exist_ok=True)

    pl.DataFrame({
        "abbreviation": ["US", "MA", "Boston", "CA"],
        "location": ["US", "25", "boston-ma", "06"],
        "location_name": ["United States", "Massachusetts", "Boston, MA", "California"],
        "population": [334_000_000, 7_000_000, 1_900_000, 39_000_000],
    }).write_csv(us_hub / "auxiliary-data" / "locations.csv")

    (us_hub / "hub-config" / "tasks.json").write_text(json.dumps({
        "rounds": [{
            "model_tasks": [
                {
                    "task_ids": {
                        "reference_date": {"optional": ["2026-11-14", "2026-11-21"]},
                        "target": {"required": ["wk inc flu hosp"]},
                        "location": {"required": ["US", "25", "boston-ma", "06"]},
                        "horizon": {"required": [0, 1]},
                    },
                    "output_type": {"quantile": {"output_type_id": {"required": ["0.025", "0.25", "0.5", "0.75", "0.975"]}}},
                },
                {
                    "task_ids": {
                        "reference_date": {"optional": ["2026-11-14", "2026-11-21"]},
                        "target": {"required": ["wk flu hosp rate change"]},
                        "location": {"required": ["US", "25"]},
                        "horizon": {"required": [0, 1]},
                    },
                    "output_type": {"pmf": {"output_type_id": {"required": ["large_decrease", "decrease", "stable", "increase", "large_increase"]}}},
                },
            ]
        }]
    }), encoding="utf-8")

    # Oracle observations covering two seasons + 2 rounds
    pl.DataFrame({
        "target": ["wk inc flu hosp"] * 8,
        "location": ["US", "US", "25", "25", "boston-ma", "boston-ma", "06", "25"],
        "target_end_date": ["2026-11-07", "2026-11-14", "2026-11-07", "2026-11-14", "2026-11-07", "2026-11-14", "2026-11-14", "2025-11-15"],
        "oracle_value": [1200.0, 1500.0, 45.0, 60.0, 12.0, 18.0, 180.0, 32.0],
    }).write_parquet(us_hub / "target-data" / "oracle.parquet")

    # Ensemble and baseline models
    for mid, mult in [("FluSight-ensemble", 1.0), ("FluSight-baseline", 0.85)]:
        for rdate, ted0, ted1, obs_mult in [
            ("2026-11-14", "2026-11-14", "2026-11-21", 1.0),
            ("2026-11-21", "2026-11-21", "2026-11-28", 1.1),
        ]:
            q_rows = []
            for loc, base_val in [("US", 1500.0), ("25", 60.0), ("boston-ma", 18.0), ("06", 180.0)]:
                for h_idx, ted in [(0, ted0), (1, ted1)]:
                    med = base_val * (1.0 + 0.08 * h_idx) * mult * obs_mult
                    for qid, qmult in [("0.025", 0.6), ("0.25", 0.85), ("0.5", 1.0), ("0.75", 1.15), ("0.975", 1.5)]:
                        q_rows.append({
                            "reference_date": rdate,
                            "target": "wk inc flu hosp",
                            "horizon": h_idx,
                            "target_end_date": ted,
                            "location": loc,
                            "output_type": "quantile",
                            "output_type_id": qid,
                            "value": med * qmult,
                        })
            for loc in ["US", "25"]:
                for cat, prob in [("large_decrease", 0.05), ("decrease", 0.15), ("stable", 0.35), ("increase", 0.35), ("large_increase", 0.10)]:
                    q_rows.append({
                        "reference_date": rdate,
                        "target": "wk flu hosp rate change",
                        "horizon": 1,
                        "target_end_date": ted1,
                        "location": loc,
                        "output_type": "pmf",
                        "output_type_id": cat,
                        "value": prob,
                    })
            df_m = pl.DataFrame(q_rows)
            p_m = us_hub / "model-output" / mid / f"{rdate}-{mid}.parquet"
            p_m.parent.mkdir(parents=True, exist_ok=True)
            df_m.write_parquet(p_m)

    # EU hub for Poland ("PL")
    eu_hub = root / "eu_respicast"
    (eu_hub / "hub-config").mkdir(parents=True, exist_ok=True)
    (eu_hub / "auxiliary-data").mkdir(parents=True, exist_ok=True)
    (eu_hub / "target-data").mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "location": ["PL", "DE"],
        "location_name": ["Poland", "Germany"],
        "population": [36_620_000, 83_445_000],
    }).write_csv(eu_hub / "auxiliary-data" / "locations.csv")
    (eu_hub / "hub-config" / "tasks.json").write_text(json.dumps({
        "rounds": [{
            "model_tasks": [{
                "task_ids": {
                    "reference_date": {"optional": ["2026-11-18"]},
                    "target": {"required": ["ILI incidence"]},
                    "location": {"required": ["PL", "DE"]},
                    "horizon": {"required": [1, 2]},
                },
                "output_type": {"quantile": {"output_type_id": {"required": ["0.025", "0.5", "0.975"]}}},
            }]
        }]
    }), encoding="utf-8")
    pl.DataFrame({
        "target": ["ILI incidence"] * 4,
        "location": ["PL", "PL", "DE", "DE"],
        "target_end_date": ["2026-11-08", "2026-11-15", "2026-11-08", "2026-11-15"],
        "oracle_value": [210.0, 245.0, 310.0, 340.0],
    }).write_parquet(eu_hub / "target-data" / "oracle.parquet")
    eu_rows = []
    for loc, base in [("PL", 245.0), ("DE", 340.0)]:
        for h_idx, ted in [(1, "2026-11-22"), (2, "2026-11-29")]:
            for qid, qm in [("0.025", 0.7), ("0.5", 1.0), ("0.975", 1.35)]:
                eu_rows.append({
                    "reference_date": "2026-11-18",
                    "target": "ILI incidence",
                    "horizon": h_idx,
                    "target_end_date": ted,
                    "location": loc,
                    "output_type": "quantile",
                    "output_type_id": qid,
                    "value": base * qm,
                })
    p_eu = eu_hub / "model-output" / "RespiCast-ensemble" / "2026-11-18-RespiCast-ensemble.parquet"
    p_eu.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(eu_rows).write_parquet(p_eu)

    return HubManager(
        data_dir=data_dir,
        cli_hubs=[us_hub, eu_hub],
        include_enclosing=False,
    )


def _build_intl_briefing_workspace(root: Path, data_dir: Path) -> HubManager:
    """Create minimal DRC (bdbv), Canada RVDSS, and China hubs in isolated temp dirs."""
    # 1. DRC Bundibugyo hub
    drc_hub = root / "bdbv_drc"
    for sub in ("hub-config", "auxiliary-data", "target-data"):
        (drc_hub / sub).mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "location": ["CD", "CD-IT"],
        "location_name": ["DRC", "Ituri"],
        "location_type": ["country", "province"],
        "parent": ["", "DRC"],
    }).write_csv(drc_hub / "auxiliary-data" / "locations.csv")
    (drc_hub / "hub-config" / "tasks.json").write_text(json.dumps({
        "rounds": [{
            "model_tasks": [{
                "task_ids": {
                    "reference_date": {"optional": ["2026-11-21", "2026-11-28"]},
                    "target": {"required": ["wk inc confirmed cases"]},
                    "location": {"required": ["CD", "CD-IT"]},
                    "horizon": {"required": [0, 1, 2]},
                },
                "output_type": {"quantile": {"output_type_id": {"required": ["0.025", "0.5", "0.975"]}}},
            }]
        }]
    }), encoding="utf-8")
    pl.DataFrame({
        "target": ["wk inc confirmed cases"] * 4,
        "location": ["CD", "CD", "CD-IT", "CD-IT"],
        "target_end_date": ["2026-11-14", "2026-11-21", "2026-11-14", "2026-11-21"],
        "oracle_value": [310.0, 290.0, 180.0, 160.0],
    }).write_parquet(drc_hub / "target-data" / "oracle.parquet")
    drc_rows = []
    for loc, base in [("CD", 290.0), ("CD-IT", 160.0)]:
        for h_idx, ted in [(0, "2026-11-28"), (1, "2026-12-05"), (2, "2026-12-12")]:
            for qid, qm in [("0.025", 0.6), ("0.5", 1.0), ("0.975", 1.5)]:
                drc_rows.append({
                    "reference_date": "2026-11-28",
                    "target": "wk inc confirmed cases",
                    "horizon": h_idx,
                    "target_end_date": ted,
                    "location": loc,
                    "output_type": "quantile",
                    "output_type_id": qid,
                    "value": base * (1.0 + 0.05 * h_idx) * qm,
                })
    p_drc = drc_hub / "model-output" / "OHTJHU-BM" / "2026-11-28-OHTJHU-BM.parquet"
    p_drc.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(drc_rows).write_parquet(p_drc)

    # 2. Canada RVDSS lab positivity hub (3 pathogens sharing positivity concept class)
    ca_hub = root / "canada_rvdss"
    for sub in ("hub-config", "auxiliary-data", "target-data"):
        (ca_hub / sub).mkdir(parents=True, exist_ok=True)
    pl.DataFrame({
        "geo_type": ["nation", "province"],
        "geo_abbr": ["ca", "on"],
        "geo_name": ["Canada", "Ontario"],
    }).write_csv(ca_hub / "auxiliary-data" / "locations.csv")
    ca_targets = ["pct wk flu lab det", "pct wk covid lab det", "pct wk rsv lab det"]
    (ca_hub / "hub-config" / "tasks.json").write_text(json.dumps({
        "rounds": [{
            "model_tasks": [{
                "task_ids": {
                    "reference_date": {"optional": ["2026-11-14", "2026-11-21"]},
                    "target": {"required": ca_targets},
                    "location": {"required": ["ca", "on"]},
                    "horizon": {"required": [0, 1]},
                },
                "output_type": {"quantile": {"output_type_id": {"required": ["0.025", "0.5", "0.975"]}}},
                "target_metadata": [
                    {"target_id": t, "target_name": t, "target_units": "percent"}
                    for t in ca_targets
                ],
            }]
        }]
    }), encoding="utf-8")
    pl.DataFrame({
        "target": [t for t in ca_targets for _ in range(2)],
        "location": ["ca", "ca"] * 3,
        "target_end_date": ["2026-11-07", "2026-11-14"] * 3,
        "oracle_value": [12.0, 14.5, 5.8, 6.4, 0.5, 0.7],
    }).write_parquet(ca_hub / "target-data" / "oracle.parquet")
    ca_rows = []
    for t, med in zip(ca_targets, [15.5, 6.1, 1.2]):
        for h_idx, ted in [(0, "2026-11-21"), (1, "2026-11-28")]:
            for qid, qm in [("0.025", 0.7), ("0.5", 1.0), ("0.975", 1.3)]:
                ca_rows.append({
                    "reference_date": "2026-11-21",
                    "target": t,
                    "horizon": h_idx,
                    "target_end_date": ted,
                    "location": "ca",
                    "output_type": "quantile",
                    "output_type_id": qid,
                    "value": med * qm,
                })
    p_ca = ca_hub / "model-output" / "AI4Casting_Hub-Simple_Ens" / "2026-11-21-AI4Casting_Hub-Simple_Ens.parquet"
    p_ca.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(ca_rows).write_parquet(p_ca)
    (ca_hub / "model-metadata").mkdir(parents=True, exist_ok=True)
    (ca_hub / "model-metadata" / "AI4Casting_Hub-Simple_Ens.yml").write_text(
        "team_abbr: AI4Casting_Hub\nmodel_abbr: Simple_Ens\ndesignated_model: true\nensemble_of_hub_models: true\n",
        encoding="utf-8",
    )

    # 3. China ILI hub (0-100 proportion scale promotion)
    cn_hub = root / "china_id"
    for sub in ("hub-config", "target-data"):
        (cn_hub / sub).mkdir(parents=True, exist_ok=True)
    (cn_hub / "hub-config" / "tasks.json").write_text(json.dumps({
        "rounds": [{
            "model_tasks": [{
                "task_ids": {
                    "reference_date": {"optional": ["2026-11-16", "2026-11-23"]},
                    "target": {"required": ["wk inc flu prop ili"]},
                    "location": {"required": ["CN"]},
                    "horizon": {"required": [0, 1]},
                },
                "output_type": {"quantile": {"output_type_id": {"required": ["0.025", "0.5", "0.975"]}}},
                "target_metadata": [{
                    "target_id": "wk inc flu prop ili",
                    "target_name": "Weekly flu ILI percentage",
                    "target_units": "proportion",
                    "scale": "proportion",
                }],
            }]
        }]
    }), encoding="utf-8")
    pl.DataFrame({
        "target": ["wk inc flu prop ili", "wk inc flu prop ili"],
        "location": ["CN", "CN"],
        "target_end_date": ["2026-10-19", "2026-10-26"],
        "oracle_value": [11.8, 12.4],
    }).write_parquet(cn_hub / "target-data" / "oracle.parquet")
    cn_rows = [
        {
            "reference_date": "2026-11-23",
            "target": "wk inc flu prop ili",
            "horizon": h_idx,
            "target_end_date": ted,
            "location": "CN",
            "output_type": "quantile",
            "output_type_id": qid,
            "value": 15.0 * qm,
        }
        for h_idx, ted in [(0, "2026-11-23"), (1, "2026-11-30")]
        for qid, qm in [("0.025", 0.7), ("0.5", 1.0), ("0.975", 1.3)]
    ]
    p_cn = cn_hub / "model-output" / "GZNL-FluLGBMCQR" / "2026-11-23-GZNL-FluLGBMCQR.parquet"
    p_cn.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(cn_rows).write_parquet(p_cn)

    return HubManager(
        data_dir=data_dir,
        cli_hubs=[drc_hub, ca_hub, cn_hub],
        include_enclosing=False,
    )


class TestBriefingFeedsAndBuilder(unittest.TestCase):
    def setUp(self):
        self.tmp_root = Path(tempfile.mkdtemp(prefix="viz_briefing_test_"))
        self.data_dir = self.tmp_root / "data"
        self.data_dir.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.tmp_root, ignore_errors=True)

    def test_constants_and_vaccine_reference(self):
        self.assertEqual(US_FIPS_TO_HHS["25"], 1)
        self.assertEqual(US_FIPS_TO_HHS["06"], 9)
        seasons = {r["season"] for r in WHO_NH_VACCINE_REFERENCE}
        self.assertIn("2026-27", seasons)
        self.assertIn("2025-26", seasons)

    def test_rank_ensemble_candidates_prefers_official_hub_ensemble(self):
        models = {
            "flusight:CADPH-FluCAT_Ensemble": {"designated": True, "targets": ["wk inc flu hosp"], "dates": ["2026-11-21"] * 90},
            "flusight:FluSight-HJudge_ensemble": {"designated": False, "targets": ["wk inc flu hosp"], "dates": ["2026-11-21"] * 35},
            "flusight:FluSight-lop_norm": {"designated": False, "targets": ["wk inc flu hosp"], "dates": ["2026-11-21"] * 92},
            "flusight:FluSight-baseline": {"designated": False, "is_baseline": True, "targets": ["wk inc flu hosp"], "dates": ["2026-11-21"] * 92},
            "flusight:FluSight-ensemble": {"designated": False, "targets": ["wk inc flu hosp"], "dates": ["2026-11-21"] * 92},
        }
        meta = {
            "flusight:FluSight-ensemble": {"ensemble_of_hub_models": True},
            "flusight:CADPH-FluCAT_Ensemble": {"ensemble_of_hub_models": False},
        }
        ranked = rank_ensemble_candidates(
            models,
            "wk inc flu hosp",
            "2026-11-21",
            get_meta=lambda m: meta.get(m, {}),
            hub_id="reich_lab_forecasting_testbed_for",
        )
        self.assertEqual(ranked[0], "flusight:FluSight-ensemble")
        self.assertEqual(display_model_name(ranked[0]), "FluSight-ensemble")
        self.assertNotIn("flusight:FluSight-baseline", ranked)

    def test_all_eight_feeds_fetch_cache_ttl_and_partial_failure(self):
        store = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        st0 = store.get_status()
        self.assertFalse(st0["any_cached"])
        self.assertEqual(set(st0["feeds"].keys()), set(FEED_SPECS.keys()))

        st1 = store.refresh_sync(force=True)
        self.assertTrue(st1["any_cached"])
        self.assertFalse(st1["refreshing"])
        for fid, entry in st1["feeds"].items():
            self.assertTrue(entry["cached"], f"{fid} should be cached")
            self.assertFalse(entry["stale"], f"{fid} should be fresh")
            self.assertIsNone(entry["error"], f"{fid} had unexpected error: {entry.get('error')}")
            self.assertGreater(entry["rows"], 0, f"{fid} returned 0 rows")

        # CDC NWSS national level: the API's all-site median where it has one, else a site-weighted
        # aggregate of the state medians (flagged is_national_agg)
        df_nw = store.read_feed("cdc_nwss")
        self.assertIsNotNone(df_nw)
        us_nw = df_nw.filter((pl.col("location_id") == "US") & (pl.col("pathogen") == "flu") & (pl.col("week_end") == "2026-11-14"))
        self.assertEqual(us_nw.height, 1)
        self.assertAlmostEqual(us_nw["wval"].item(), 3.10, places=2)
        self.assertFalse(us_nw["is_national_agg"].item())
        us_prev = df_nw.filter((pl.col("location_id") == "US") & (pl.col("pathogen") == "flu") & (pl.col("week_end") == "2026-11-07"))
        self.assertAlmostEqual(us_prev["wval"].item(), 3.5, places=2)
        self.assertTrue(us_prev["is_national_agg"].item())

        # Verify CFA Rt deduplicated to newest as_of (1.14, Growing)
        df_rt = store.read_feed("cdc_cfa_rt")
        ma_rt = df_rt.filter((pl.col("location_id") == "25") & (pl.col("pathogen") == "flu"))
        self.assertEqual(ma_rt.height, 1)
        self.assertAlmostEqual(ma_rt["median"].item(), 1.14, places=2)
        self.assertEqual(ma_rt["category"].item(), "Growing")

        # Verify Nextstrain regional clade sums (~1.0 within North America H3N2)
        df_ns = store.read_feed("nextstrain_clades")
        na_h3 = df_ns.filter((pl.col("region") == "North America") & (pl.col("subtype") == "A(H3N2)") & (pl.col("date") == df_ns["date"].max()))
        self.assertAlmostEqual(sum(na_nw for na_nw in na_h3["frequency"].to_list()), 1.0, places=2)

        # Memoized read_feed returns same cached DataFrame instance on unchanged mtime
        self.assertIs(store.read_feed("cdc_nwss"), df_nw)

        # Refresh with partial upstream failure preserves existing Parquet file cleanly
        failing_store = BriefingFeedStore(self.data_dir, fetcher=_fixture_router(fail_urls=("atcp-73re.json",)))
        st2 = failing_store.refresh_sync(force=True)
        self.assertIsNotNone(st2["feeds"]["cdc_nwss"]["error"])
        self.assertTrue(st2["feeds"]["cdc_nwss"]["cached"])
        self.assertGreater(failing_store.read_feed("cdc_nwss").height, 0)

        # Verify DRC OCHA national + zone rows, sanitized WHO DON HTML, and Polars delay percentiles
        df_ocha = store.read_feed("drc_ebola_ocha")
        self.assertGreater(df_ocha.filter(pl.col("location_level") == "0").height, 0)
        self.assertGreater(df_ocha.filter(pl.col("location_level") == "3").height, 0)
        df_don = store.read_feed("who_don_drc")
        self.assertEqual(df_don["don_id"][0], "2026-DON630")
        self.assertNotIn("<p>", df_don["summary"][0])
        self.assertNotIn("&nbsp;", df_don["overview"][0])
        df_del = store.read_feed("bdbv_delays")
        drc_nat_14 = df_del.filter((pl.col("location_name") == "DRC") & (pl.col("date") == "2026-11-14"))
        self.assertEqual(drc_nat_14.height, 1)
        self.assertEqual(drc_nat_14["n_cases"].item(), 90)
        self.assertEqual(drc_nat_14["as_of"].item(), "2026-11-22")
        self.assertAlmostEqual(drc_nat_14["median_days"].item(), 6.0, places=1)

    def test_briefing_builder_us_ma_substate_and_poland(self):
        mgr = _build_us_and_eu_workspace(self.tmp_root, self.data_dir)
        mgr.briefing_feeds = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        mgr.briefings.feed_store = mgr.briefing_feeds

        # 1. Uncached external feeds -> no fabricated surveillance metrics
        uncached_us = mgr.briefings.build_briefing("US")
        self.assertFalse(uncached_us["empty"])
        self.assertFalse(uncached_us["virology"]["feeds_cached"])
        self.assertEqual(uncached_us["virology"]["wastewater"], [])
        self.assertEqual(uncached_us["place"]["key"], "US")

        # 2. Populate external feeds
        mgr.briefing_feeds.refresh_sync(force=True)

        # Massachusetts state briefing
        ma = mgr.briefings.build_briefing("25")
        self.assertEqual(ma["place"]["key"], "25")
        self.assertEqual(ma["place"]["hhs_region"], 1)
        self.assertGreaterEqual(len(ma["signals"]), 1)
        sig0 = ma["signals"][0]
        self.assertIsNotNone(sig0["fan"])
        self.assertEqual(sig0["model_display"], "FluSight-ensemble")
        self.assertIsNotNone(sig0["rate_change_pmf"])
        self.assertEqual(len(ma["virology"]["wastewater"]), 2)
        self.assertEqual(len(ma["virology"]["cfa_rt"]), 1)
        self.assertIsNotNone(ma["virology"]["flu_subtypes"])
        self.assertGreaterEqual(len(ma["virology"]["clades"]), 2)
        h3 = next(c for c in ma["virology"]["clades"] if c["subtype"] == "A(H3N2)")
        # GISAID-based: shown in the briefing only, credited and linked back to Nextstrain
        self.assertEqual((h3["source_url"], h3["provenance"]), ("https://nextstrain.org/seasonal-flu/h3n2/ha/2y", "GISAID"))
        self.assertEqual(ma["calibration"], [])
        self.assertTrue(any(k.get("signal_id") == sig0["signal_id"] for k in ma["kpis"]))
        # Ensure strict factual prose (no loaded adjectives/medical advice)
        prose = " ".join(ma["summary"]["paragraphs"]).lower()
        for banned in ("alarming", "surge", "crisis", "panic", "you should"):
            self.assertNotIn(banned, prose)

        # US briefing carries sub-region deep-link metadata for peer rows
        us = mgr.briefings.build_briefing("US")
        self.assertIsNotNone(us["peers"].get("hub_id"))
        self.assertIsNotNone(us["peers"].get("target_id"))
        if us["peers"]["rows"]:
            self.assertIn("location_id", us["peers"]["rows"][0])

        # Poland has no sub-regions so peers section should be empty, and includes ECDC ERVISS + WHO fallback
        pl_brief = mgr.briefings.build_briefing("PL")
        self.assertEqual(pl_brief["place"]["key"], "PL")
        self.assertEqual(pl_brief["place"]["clade_region"], "Europe")
        self.assertIsNotNone(pl_brief["virology"]["flu_subtypes"])
        self.assertEqual(pl_brief["virology"]["wastewater"], [])  # zero US-only mock panels for Poland
        self.assertEqual(pl_brief["peers"]["rows"], [])
        ecdc = pl_brief["virology"].get("ecdc_surveillance") or []
        self.assertTrue(any(e["indicator"] == "sentinel_positivity" and e["pathogen"] == "flu" and e["latest_value"] == 7.5 for e in ecdc))
        self.assertTrue(any(e["indicator"] == "sentinel_positivity" and e["pathogen"] == "covid-19" and "EU/EEA" in e["geo_scope"] for e in ecdc))
        self.assertTrue(any(e["indicator"] == "ili_rate" and e["latest_value"] == 288.1 for e in ecdc))
        # WHO FluNet RSV fallback present since Poland has no RSV row in mock ECDC
        self.assertTrue(any(e["source"] == "WHO FluNet" and e["pathogen"] == "rsv" for e in ecdc))

    def test_ecdc_erviss_parser_and_partial_failure(self):
        self.assertEqual(_iso_yearweek_to_sunday("2026-W46"), "2026-11-15")
        df = fetch_ecdc_erviss(_fixture_router(fail_urls=("SARIRates.csv",)))
        self.assertGreater(df.height, 0)
        # Age 0-4 filtered out; only total retained
        pl_flu = df.filter((pl.col("location_id") == "PL") & (pl.col("pathogen") == "flu") & (pl.col("week_end") == "2026-11-15"))
        self.assertEqual(pl_flu.height, 1)
        self.assertAlmostEqual(pl_flu["value"].item(), 7.5, places=2)
        self.assertEqual(df.filter(pl.col("location_id") == "EU").height, 2)

    def test_briefing_http_endpoints(self):
        mgr = _build_us_and_eu_workspace(self.tmp_root, self.data_dir)
        mgr.briefing_feeds = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        mgr.briefings.feed_store = mgr.briefing_feeds
        mgr.briefing_feeds.refresh_sync(force=True)

        class _TestHandler(SandboxRequestHandler):
            hub_manager = mgr
            def log_message(self, format, *args):
                return

        socketserver.ThreadingTCPServer.allow_reuse_address = True
        httpd = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _TestHandler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        conn = None
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/api/next/briefing?place=25")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertEqual(body["place"]["key"], "25")

            conn.request("GET", "/api/next/briefing/status")
            resp = conn.getresponse()
            st = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 200)
            self.assertTrue(st["any_cached"])

            # POST /api/briefing/refresh rejects non-JSON Content-Type
            conn.request("POST", "/api/briefing/refresh", body="{}", headers={"Content-Type": "text/plain"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 415)

            # POST /api/briefing/refresh accepts valid JSON and triggers background thread
            conn.request("POST", "/api/briefing/refresh", body=json.dumps({"feeds": ["cdc_nwss"], "force": False}), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            ref_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 202)
            self.assertIn("status", ref_body)
            # Wait briefly so background thread exits before tearDown removes temp dir
            for _ in range(40):
                if not mgr.briefing_feeds.get_status()["refreshing"]:
                    break
                time.sleep(0.05)

            # Bad feed id -> 400
            conn.request("POST", "/api/briefing/refresh", body=json.dumps({"feeds": ["nonexistent_feed"]}), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 400)
        finally:
            if conn is not None:
                conn.close()
            httpd.shutdown()
            httpd.server_close()

    def test_fmt_date_short_and_stale_signal_filtering(self):
        from viz.core.briefings import _fmt_date_short
        self.assertEqual(_fmt_date_short("2022-10-16", ref_iso="2026-11-21"), "Oct 16, 2022")
        self.assertEqual(_fmt_date_short("2026-11-14", ref_iso="2026-11-21"), "Nov 14")

    def test_international_hubs_ensemble_ranking_and_active_round_selection(self):
        from viz.core.briefings import _pick_latest_round_for_target

        models = {
            "ont:AI4Casting_Hub-Quantile_Baseline": {"designated": True, "is_baseline": True, "targets": ["t"], "dates": ["2026-11-21"] * 10},
            "ont:AI4Casting_Hub-Ensemble_v1": {"designated": True, "targets": ["t"], "dates": ["2026-11-14"] * 50},
            "ont:AI4Casting_Hub-Simple_Ens": {"designated": True, "targets": ["t"], "dates": ["2026-11-21"] * 2},
            "ont:AI4Casting_Hub-Team_Ens": {"designated": True, "targets": ["t"], "dates": ["2026-11-21"] * 2},
            "ont:UGuelph-CompositeCurve": {"designated": True, "targets": ["t"], "dates": ["2026-11-21"] * 40},
        }
        meta = {
            "ont:AI4Casting_Hub-Ensemble_v1": {"ensemble_of_hub_models": True},
            "ont:AI4Casting_Hub-Simple_Ens": {"ensemble_of_hub_models": True},
            "ont:AI4Casting_Hub-Team_Ens": {"ensemble_of_hub_models": True},
            "ont:UGuelph-CompositeCurve": {"ensemble_of_hub_models": True},
        }
        ranked = rank_ensemble_candidates(models, "t", "2026-11-21", get_meta=lambda m: meta.get(m, {}), hub_id="ontario_hosp")
        self.assertEqual(ranked[0], "ont:AI4Casting_Hub-Simple_Ens")
        self.assertNotIn("ont:AI4Casting_Hub-Quantile_Baseline", ranked)

        # No-ensemble fallback prioritizes designated=True, then longest round history
        no_ens_models = {
            "cn:GZNL-FluLGBMCQR": {"designated": False, "targets": ["f"], "dates": ["2026-11-23"] * 10},
            "cn:GZNL-NextWave": {"designated": True, "targets": ["f"], "dates": ["2026-11-23"] * 4},
            "cn:MUST-SEIRS": {"designated": True, "targets": ["f"], "dates": ["2026-11-23"] * 8},
        }
        no_ens_ranked = rank_ensemble_candidates(no_ens_models, "f", "2026-11-23", get_meta=lambda _m: {})
        self.assertEqual(no_ens_ranked[:3], ["cn:MUST-SEIRS", "cn:GZNL-NextWave", "cn:GZNL-FluLGBMCQR"])

        # _pick_latest_round_for_target skips retired (>14d stale) ensemble in favor of active models
        class _DummyLoader:
            def __init__(self, ms, mdict):
                self._ms = ms
                self._md = mdict
            def scan_models(self):
                return self._ms
            def get_model_metadata(self, mid):
                return self._md.get(mid, {})
            def get_forecast_seasons(self):
                return []
            def get_latest_reference_date(self):
                return None

        class _DummyCtx:
            def __init__(self, ms, mdict):
                self.loader = _DummyLoader(ms, mdict)

        cn_models = {
            "CNCovidHub-ensemble": {"designated": True, "targets": ["t"], "dates": ["2026-08-31"]},
            "GZNL-Mantis": {"designated": True, "targets": ["t"], "dates": ["2026-11-23"]},
        }
        cn_meta = {"CNCovidHub-ensemble": {"ensemble_of_hub_models": True}}
        self.assertEqual(_pick_latest_round_for_target(_DummyCtx(cn_models, cn_meta), "t"), "2026-11-23")
        # But keeps active ensemble within 14d of latest_any
        ca_models = {
            "AI4Casting_Hub-Simple_Ens": {"designated": True, "targets": ["t"], "dates": ["2026-11-21"]},
            "JHU-DMD": {"designated": True, "targets": ["t"], "dates": ["2026-11-28"]},
        }
        ca_meta = {"AI4Casting_Hub-Simple_Ens": {"ensemble_of_hub_models": True}}
        self.assertEqual(_pick_latest_round_for_target(_DummyCtx(ca_models, ca_meta), "t"), "2026-11-21")

        # Non-official team model named "*ensemble" ahead by 1 week must not hijack official hub ensemble
        hijack_models = {
            "FluSight-ensemble": {"designated": False, "targets": ["t"], "dates": ["2026-11-21"]},
            "TeamX-ensemble": {"designated": True, "targets": ["t"], "dates": ["2026-11-28"]},
        }
        hijack_meta = {
            "FluSight-ensemble": {"ensemble_of_hub_models": True},
            "TeamX-ensemble": {"ensemble_of_hub_models": False},
        }
        self.assertEqual(_pick_latest_round_for_target(_DummyCtx(hijack_models, hijack_meta), "t"), "2026-11-21")

        # US hub with "Central" / "East" regions must not be hijacked by Ontario health region refs
        from viz.core.geo import build_geo_graph
        from viz.core.catalog import classify_geo_kind, canonical_place_key
        us_locs = build_geo_graph(None, tasks_config=None, observed_locations=["25", "Central", "East"]).to_legacy_locations_map()
        self.assertNotEqual(us_locs["Central"].get("canonical_id"), "CA:ON:Central")
        self.assertNotEqual(classify_geo_kind(us_locs), "ca-ontario")
        self.assertEqual(canonical_place_key("us_mc", "Central", us_locs["Central"], "us-metrocast")[0], "Central")

    def test_drc_canada_and_china_briefings(self):
        mgr = _build_intl_briefing_workspace(self.tmp_root, self.data_dir)
        mgr.briefing_feeds = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        mgr.briefings.feed_store = mgr.briefing_feeds
        mgr.briefing_feeds.refresh_sync(force=True)

        # DR Congo briefing
        cd = mgr.briefings.build_briefing("CD")
        self.assertEqual(cd["place"]["key"], "CD")
        self.assertEqual(cd["place"]["jurisdiction_scope"], "cd")
        self.assertEqual(cd["virology"]["vaccine_reference"], [])
        self.assertIsNone(cd["virology"]["vaccine_season"])
        drc = cd["drc_ebola"]
        self.assertTrue(drc["feeds_cached"])
        self.assertEqual(drc["national"]["cum_cases"], 11762)
        self.assertEqual(drc["national"]["cum_deaths"], 5775)
        self.assertAlmostEqual(drc["national"]["cfr_pct"], 49.1, places=1)
        self.assertEqual(drc["national"]["new_cases_14d"], 612)
        self.assertEqual(drc["health_zones"]["rows"][0]["name"], "Bunia")
        self.assertEqual(drc["latest_don"]["don_id"], "2026-DON630")
        self.assertEqual(drc["reporting_delays"]["mature_week"]["median_days"], 6.0)
        self.assertGreaterEqual(len(drc["provinces"]), 1)
        self.assertEqual(drc["provinces"][0]["place_key"], "CD-IT")
        cd_prose = " ".join(cd["summary"]["paragraphs"]).lower()
        for banned in ("alarming", "surge", "crisis", "panic", "you should"):
            self.assertNotIn(banned, cd_prose)

        # Canada briefing preserves all 3 RVDSS pathogen positivity targets
        ca = mgr.briefings.build_briefing("CA")
        self.assertEqual(ca["place"]["jurisdiction_scope"], "ca")
        self.assertEqual(ca["place"]["clade_region"], "North America")
        ca_cids = {s["concept_id"] for s in ca["signals"]}
        self.assertEqual(ca_cids, {"flu_lab_positivity", "covid19_lab_positivity", "rsv_lab_positivity"})
        self.assertEqual({s["pathogen"] for s in ca["signals"]}, {"influenza", "covid19", "rsv"})
        self.assertEqual(ca["signals"][0]["model_display"], "AI4Casting_Hub-Simple_Ens")

        # China briefing promotes 0-100 proportion values to percentage without 100x scaling
        from viz.core.briefings import _clean_signal_label
        self.assertEqual(_clean_signal_label("Dengue cases", "COVID-19", "covid19"), "Dengue cases")
        cn = mgr.briefings.build_briefing("CN")
        self.assertEqual(cn["place"]["jurisdiction_scope"], "cn")
        cn_flu = cn["signals"][0]
        self.assertEqual(cn_flu["pathogen"], "influenza")
        self.assertEqual(cn_flu["scale"], "percentage")
        self.assertEqual(cn_flu["unit"], "%")
        self.assertAlmostEqual(cn_flu["latest_obs"], 12.4, places=1)
        self.assertAlmostEqual(cn_flu["forecast_end_median"], 15.0, places=1)


class TestBriefingFeedValueFixes(unittest.TestCase):
    """Regressions for values briefings showed wrong: NWSS means, UKHSA daily cadence, FluNet >100%."""

    def setUp(self):
        self.tmp_root = Path(tempfile.mkdtemp(prefix="viz_briefing_fix_"))
        self.data_dir = self.tmp_root / "data"

    def tearDown(self):
        shutil.rmtree(self.tmp_root, ignore_errors=True)

    def test_nwss_requests_site_medians_and_survives_national_failure(self):
        seen = []
        base = _fixture_router()

        def fetch(url, timeout):
            seen.append(url)
            return base(url, timeout)

        df = fetch_cdc_nwss(fetch)
        nwss_urls = [u for u in seen if "atcp-73re.json" in u]
        self.assertEqual(len(nwss_urls), 2)
        for u in nwss_urls:
            q = urllib.parse.unquote_plus(u)
            self.assertIn("median(site_wval::number)", q)
            self.assertNotIn("avg(", q)
        self.assertEqual(df.filter(pl.col("location_id") == "US").height, 3)

        def national_fails(url, timeout):
            if "atcp-73re.json" in url and "state_territory" not in url:
                raise RuntimeError("national query down")
            return base(url, timeout)

        df_fb = fetch_cdc_nwss(national_fails)
        us = df_fb.filter(pl.col("location_id") == "US")
        self.assertEqual(us.height, 3)
        self.assertTrue(us["is_national_agg"].all())
        flu_14 = us.filter((pl.col("pathogen") == "flu") & (pl.col("week_end") == "2026-11-14"))
        # site-weighted mean of state medians: (4.2*18 + 1.8*30) / 48
        self.assertAlmostEqual(flu_14["wval"].item(), 2.7, places=2)

    def test_flunet_fetches_every_row_or_fails(self):
        import viz.core.briefing_feeds as bf

        def rec(cc, wk, origin):
            return {"ISO2": cc, "COUNTRY_CODE": cc, "COUNTRY_AREA_TERRITORY": cc, "WHOREGION": "EUR",
                    "ISO_WEEKSTARTDATE": wk, "ORIGIN_SOURCE": origin, "SPEC_PROCESSED_NB": 10, "INF_ALL": 2}

        year_rows = [rec("NL", "2026-11-30", "SENTINEL"), rec("NL", "2026-11-30", "NONSENTINEL"), rec("FR", "2026-11-30", "SENTINEL")]
        calls = []

        def http_get(url, timeout, short=False):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            year = int(q["$filter"][0].split()[-1])
            skip, top = int(q["$skip"][0]), int(q["$top"][0])
            calls.append((year, skip, "$orderby" in q))
            rows = year_rows if year == date.today().year else []
            page = rows[skip:skip + top]
            if short and skip:
                page = []
            return json.dumps({"@odata.count": len(rows), "value": page}).encode()

        with mock.patch.object(bf, "FLUNET_PAGE", 2):
            df = fetch_who_flunet(http_get)
        self.assertEqual(sorted(df["location_id"].to_list()), ["FR", "NL"])
        self.assertEqual(df.filter(pl.col("location_id") == "NL")["flu_pos_den"].item(), 20)  # both NL reports
        this = [c for c in calls if c[0] == date.today().year]
        self.assertEqual(this, [(this[0][0], 0, False), (this[0][0], 0, True), (this[0][0], 2, True)])  # re-paged in order
        self.assertEqual({c[0] for c in calls}, set(range(date.today().year - bf.FLUNET_YEARS, date.today().year + 1)))
        with mock.patch.object(bf, "FLUNET_PAGE", 2), self.assertRaises(RuntimeError):
            fetch_who_flunet(lambda url, timeout: http_get(url, timeout, short=True))  # a short year fails, not truncates

    def test_notifiable_measles_and_city_feeds_parse(self):
        from viz.core.briefing_feeds import fetch_cdc_nndss, fetch_infodengue_br, fetch_who_measles

        nn = fetch_cdc_nndss(_fixture_router())
        self.assertEqual(nn.height, 9)
        vi = nn.filter(pl.col("location") == "U.S. Virgin Islands").row(0, named=True)
        self.assertEqual((vi["cases"], vi["week_start"]), (0, "2026-11-22"))  # MMWR 2026 week 47 starts Sunday 22 Nov
        with mock.patch("viz.core.briefing_feeds.json.loads", side_effect=[[{"n": "10"}]]):
            with self.assertRaises(RuntimeError):  # fewer rows than the count promised
                fetch_cdc_nndss(_fixture_router())

        ms = fetch_who_measles(_fixture_router())
        afg = ms.filter((pl.col("country_code") == "AFG") & (pl.col("month_start") == "2026-11-01")).row(0, named=True)
        self.assertEqual((afg["measles_total"], afg["measles_lab_confirmed"], afg["rubella_total"]), (200, 80, 1))
        self.assertIsNone(ms.filter(pl.col("country_code") == "ROU")["measles_clinical"].item())

        def moved(url, timeout):
            if "epi-curve" in url:
                return _measles_workbook([["Country", "ISO3", "Year", "Month", "Cases"]])
            return _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):
            fetch_who_measles(moved)

        idg = fetch_infodengue_br(_fixture_router())
        self.assertEqual(sorted(idg["geocode"].unique().to_list()), ["3509502"])  # only cities over the cut-off
        self.assertEqual(idg.filter(pl.col("disease") == "dengue").height, 2)
        self.assertEqual(idg.filter(pl.col("disease") == "chikungunya")["uf"].item(), "SP")

    def test_hospital_wastewater_gho_and_canada_feeds_parse(self):
        from viz.core.briefing_feeds import (fetch_cdc_nhsn_hrd, fetch_cdc_respnet, fetch_cdc_ww_targeted, fetch_phac_rvdss,
                                             fetch_who_gho)

        hrd = fetch_cdc_nhsn_hrd(_fixture_router())
        ma = hrd.filter((pl.col("location") == "MA") & (pl.col("week_end") == "2026-12-05"))
        self.assertEqual(dict(ma.select(pl.concat_str("metric", "age", separator="/"), "value").iter_rows()),
                         {"admissions/all": 294.0, "admissions/0-4": 20.0, "bed_share/all": 2.51, "icu_patients/all": 40.0})
        self.assertEqual(hrd.filter((pl.col("location") == "MA") & (pl.col("week_end") == "2026-11-28")).height, 3)

        rn = fetch_cdc_respnet(_fixture_router())
        self.assertEqual(sorted(rn["age"].to_list()), ["0-17", "65+", "<1", "all", "all"])  # an unknown age is dropped
        flu = rn.filter(pl.col("network") == "FluSurv-NET")
        self.assertEqual(dict(flu.select("rate_type", "rate").iter_rows()), {"observed": 2.4, "age_adjusted": 2.6})

        ww = fetch_cdc_ww_targeted(_fixture_router())
        tx = ww.filter((pl.col("pathogen") == "measles") & (pl.col("location") == "TX")).row(0, named=True)
        self.assertEqual((tx["sites"], tx["sites_detected"], tx["week_start"]), (2, 1, "2026-11-29"))
        us = ww.filter((pl.col("pathogen") == "measles") & (pl.col("location") == "US")).row(0, named=True)
        self.assertEqual((us["sites"], us["sites_detected"]), (3, 1))
        self.assertEqual(ww.filter(pl.col("pathogen") == "mpox")["strata"].unique().to_list(), ["clade=i"])

        gho = fetch_who_gho(_fixture_router())
        self.assertEqual(gho.filter(pl.col("code") == "WHS3_62").rows(), [("WHS3_62", "NGA", 2024, 1000.0, None, None)])
        self.assertEqual(gho.filter(pl.col("code") == "MDG_0000000020").select("low", "high").row(0), (300.0, 570.0))

        cv = fetch_phac_rvdss(_fixture_router())
        self.assertEqual(cv.height, 3)  # the all-N/A row is dropped
        self.assertEqual(cv.filter(pl.col("province") == "Canada")["detections"].item(), 1500)

        def renamed(url, timeout):
            if "RVD_WeeklyData" in url:
                return b"region,prov,date,virus,tests,detections\n"
            return _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):
            fetch_phac_rvdss(renamed)

    def test_covid_deaths_sentinelles_and_swiss_feeds_parse(self):
        from viz.core.briefing_feeds import fetch_foph_ch, fetch_nchs_deaths, fetch_sentinelles_fr, fetch_who_covid

        wc = fetch_who_covid(_fixture_router())
        self.assertEqual(wc.rows(), [("JP", "2026-11-15", 4000, 12), ("JP", "2026-11-22", 4500, None)])  # empty row dropped

        nd = fetch_nchs_deaths(_fixture_router())
        ma = dict(nd.filter(pl.col("state") == "Massachusetts").select("cause", "deaths").iter_rows())
        self.assertEqual(ma, {"influenza": 14, "pneumonia": 38, "all": 708})  # the suppressed COVID-19 cell is no row, not 0

        sf = fetch_sentinelles_fr(_fixture_router())
        self.assertEqual(sf["week_start"].unique().to_list(), ["2026-11-30"])  # ISO 2026-W49 starts Monday 30 November
        fr = sf.filter((pl.col("indicator") == 3) & (pl.col("geo") == "FR")).row(0, named=True)
        self.assertEqual((fr["rate"], fr["rate_low"], fr["rate_high"], fr["cases"]), (317.0, 296.0, 338.0, 227226))
        self.assertEqual(sf.height, 4 * 3)

        def limited(url, timeout, calls=[]):
            if "sentiweb" in url and url not in calls:
                calls.append(url)
                raise urllib.error.HTTPError(url, 429, "Too many requests", {}, None)
            return _fixture_router()(url, timeout)

        with mock.patch("viz.core.briefing_feeds.time.sleep") as slept:
            self.assertEqual(fetch_sentinelles_fr(limited).height, 12)  # each 429 waits once and retries
        self.assertEqual(slept.call_count, 8)

        ch = fetch_foph_ch(_fixture_router())
        flu = ch.filter(pl.col("dataset") == "INFLUENZA_oblig")
        self.assertEqual(sorted(zip(flu["georegion"], flu["type"])), [("CH", "A"), ("CH", "all"), ("ZH", "all")])
        self.assertEqual(flu["period_start"].unique().to_list(), ["2026-11-30"])
        self.assertFalse(flu.filter(pl.col("georegion") == "ZH")["complete"].item())
        ms = ch.filter(pl.col("dataset") == "MEASLES_oblig").row(0, named=True)
        self.assertEqual((ms["georegion"], ms["cadence"], ms["period_start"], ms["value"]), ("CHFL", "month", "2026-10-01", 3.0))
        sen = ch.filter(pl.col("dataset") == "INFLUENZA_sentinella")
        self.assertEqual(sorted(sen["agegroup"].to_list()), ["0-4", "all"])

        def broken(url, timeout):
            if "idd.bag.admin.ch" in url and "MEASLES" not in url:
                raise RuntimeError("down")
            return _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):  # more than a couple of missing exports is an outage, not a gap
            fetch_foph_ch(broken)

    def test_ukhsa_hong_kong_and_fluvax_feeds_parse(self):
        from viz.core.briefing_feeds import fetch_cdc_fluvax, fetch_chp_hk, fetch_ukhsa_more

        uk = fetch_ukhsa_more(_fixture_router())
        hmpv = uk.filter(pl.col("metric") == "hMPV_testing_positivityByWeek")
        self.assertEqual(hmpv.select("date", "value").rows(), [("2026-11-23", 5.0), ("2026-11-30", 6.1)])  # both pages
        adm = uk.filter(pl.col("metric") == "influenza_healthcare_hospitalAdmissionRateByWeek")
        self.assertEqual(sorted(adm["age"].to_list()), ["00-04", "85", "85+", "all"])  # one-sex row dropped; the mapper settles 85
        ms = uk.filter(pl.col("metric") == "measles_cases_casesByOnsetWeek").sort("date")
        self.assertEqual(ms.select("date", "value", "in_delay").rows(), [("2026-11-23", 20.0, False), ("2026-11-30", 12.0, True)])

        def down(url, timeout):
            if "ukhsa-dashboard" in url and "London" not in url:
                raise RuntimeError("down")
            return _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):  # most requests failing is an outage, not a quiet week
            fetch_ukhsa_more(down)

        hk = fetch_chp_hk(_fixture_router())
        fx = hk.filter(pl.col("dataset") == "flu_express")
        self.assertEqual(fx.filter(pl.col("name") == "ILI_FMC").select("period_start", "period_end", "value").rows(),
                         [("2026-11-22", "2026-11-28", 8.5), ("2026-11-29", "2026-12-05", 10.0)])
        self.assertEqual(fx.filter(pl.col("name") == "SevereCase_65_higher").height, 1)  # a blank cell is no row
        nid = hk.filter(pl.col("dataset") == "notifiable")
        y = date.today().year
        dengue = nid.filter(pl.col("name") == "Dengue fever").sort("period_start")
        self.assertEqual(dengue.height, 2 * 10)  # two years of January-October; November and December not out yet
        self.assertEqual(dengue.row(0, named=True)["period_start"], f"{y - 1}-01-01")
        self.assertEqual(dengue.filter(pl.col("period_start") == f"{y}-02-01")["period_end"].item(), f"{y}-02-{29 if y % 4 == 0 else 28}")

        fv = fetch_cdc_fluvax(_fixture_router())
        ma = fv.filter(pl.col("geography") == "Massachusetts").sort("month_start")
        self.assertEqual(ma.select("month_start", "age", "coverage", "lower", "upper").rows()[:2],
                         [("2025-11-01", ">=6 Months", 45.1, 43.0, 47.2), ("2026-01-01", "18-49 Years", 30.2, 27.9, 32.5)])
        self.assertNotIn("Texas", fv["geography"].to_list())  # "NR" is no estimate

    def test_scotland_and_japan_feeds_parse(self):
        from viz.core.briefing_feeds import JIHS_REFETCH_WEEKS, fetch_jihs_idwr, fetch_phs_scot

        sc = fetch_phs_scot(_fixture_router())
        self.assertEqual(sorted(sc["dataset"].unique().to_list()), ["admissions", "beds", "cases", "icu", "positivity"])
        lothian = sc.filter(pl.col("geo_name") == "NHS Lothian").row(0, named=True)
        self.assertEqual((lothian["value"], lothian["rate"], lothian["week_start"]), (300.0, 32.1, "2026-11-23"))
        flu = sc.filter((pl.col("dataset") == "cases") & (pl.col("pathogen") == "Influenza (All)"))
        self.assertEqual(flu["geo_name"].to_list(), ["NHS Lothian"])  # the board table's Scotland total is left out
        self.assertEqual(sc.filter((pl.col("dataset") == "admissions") & (pl.col("age") == "<1"))["value"].to_list(), [25.0])  # both sexes
        self.assertNotIn("SB0801", sc["geo_code"].to_list())
        pos = sc.filter((pl.col("dataset") == "positivity") & (pl.col("age") == "all")).row(0, named=True)
        self.assertEqual((pos["value"], pos["positive"], pos["tested"]), (10.0, 400, 4000))

        jp = fetch_jihs_idwr(_fixture_router())
        sen = jp.filter((pl.col("table") == "sentinel") & (pl.col("week_start") == "2026-11-23"))  # ISO 2026-W48 starts 23 November
        flu = sen.filter((pl.col("prefecture") == "Hokkaido") & pl.col("disease").str.starts_with("Influenza")).row(0, named=True)
        self.assertEqual((flu["cases"], flu["per_sentinel"]), (5104, 30.93))
        hfmd = sen.filter((pl.col("prefecture") == "Hokkaido") & (pl.col("disease") == "Hand, foot and mouth disease")).row(0, named=True)
        self.assertEqual((hfmd["cases"], hfmd["per_sentinel"]), (0, 0.0))  # "-" is none reported
        sfts = jp.filter((pl.col("disease") == "Severe Fever with Thrombocytopenia Syndrome(SFTS)") & (pl.col("prefecture") == "Total No."))
        self.assertEqual(sfts["cases"].unique().to_list(), [3])  # the current week, not the year to date
        self.assertEqual(jp["week_start"].min(), "2023-01-02")
        self.assertEqual(jp.filter(pl.col("table") == "ari")["week_start"].min(), "2025-04-07")

        calls = []

        def counted(url, timeout):
            calls.append(url)
            return _fixture_router()(url, timeout)

        since = jp["week_start"].max()
        recent = fetch_jihs_idwr(counted, since=since)
        self.assertEqual(recent["week_start"].n_unique(), JIHS_REFETCH_WEEKS + 1)  # from a little before the cache's latest week
        self.assertEqual(len(calls), 3 * (JIHS_REFETCH_WEEKS + 1))

        def gaps(url, timeout):
            if "/2024/" in url:
                raise RuntimeError("404")
            return _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):  # a missing year is a broken source, not a quiet one
            fetch_jihs_idwr(gaps)

    def test_incremental_feed_refetches_only_recent_weeks(self):
        from viz.core.briefing_feeds import JIHS_REFETCH_WEEKS, BriefingFeedStore

        calls = []

        def counted(url, timeout):
            calls.append(url)
            return _fixture_router()(url, timeout)

        with tempfile.TemporaryDirectory() as tmp:
            store = BriefingFeedStore(Path(tmp), fetcher=counted)
            store.refresh_sync(feed_ids=["jihs_idwr"], force=True)
            first = pl.read_parquet(store.feed_path("jihs_idwr"))
            full = len(calls)
            self.assertGreater(full, 400)
            calls.clear()
            store._mem_cache.clear()
            store.refresh_sync(feed_ids=["jihs_idwr"], force=True)
            self.assertEqual(len(calls), 3 * (JIHS_REFETCH_WEEKS + 1))  # only the recent weeks
            again = pl.read_parquet(store.feed_path("jihs_idwr"))
            self.assertEqual(again.height, first.height)  # the older history came from the cache
            self.assertEqual(again["week_start"].min(), "2023-01-02")

    def test_rolling_window_feeds_keep_older_history(self):
        from viz.core.briefing_feeds import BriefingFeedStore

        with tempfile.TemporaryDirectory() as tmp:
            store = BriefingFeedStore(Path(tmp), fetcher=_fixture_router())
            store.refresh_sync(feed_ids=["phac_rvdss"], force=True)
            path = store.feed_path("phac_rvdss")
            old = pl.read_parquet(path)
            earlier = old.with_columns(pl.lit("2025-12-06").alias("week_end"), pl.lit(7).cast(pl.Int64).alias("detections"))
            stale_in_window = old.head(1).with_columns(pl.lit(999).cast(pl.Int64).alias("detections"))
            pl.concat([earlier, stale_in_window]).write_parquet(path)
            store._mem_cache.clear()
            store.refresh_sync(feed_ids=["phac_rvdss"], force=True)
            now = pl.read_parquet(path)
            self.assertEqual(now.filter(pl.col("week_end") == "2025-12-06").height, 3)  # last season carried over
            self.assertNotIn(999, now["detections"].to_list())  # inside the new window, the new pull wins
            self.assertEqual(now.height, 6)

    def test_new_global_and_national_feeds_parse(self):
        from viz.core.briefing_feeds import fetch_rki_resp, fetch_who_dengue, fetch_who_fluid

        fid = fetch_who_fluid(_fixture_router())
        fr = fid.filter((pl.col("country_code") == "FRA") & (pl.col("age_group") == "all")).row(0, named=True)
        self.assertEqual((fr["ili_case"], fr["sari_case"], fr["sari_deaths"], fr["intensity"], fr["impact"]), (900, 120, 4, 2, 1))
        self.assertIsNone(fr["geospread"])  # 0 means "no information"
        self.assertEqual(sorted(fid.filter(pl.col("country_code") == "FRA")["age_group"].to_list()), ["0-4", "65+", "all"])

        dg = fetch_who_dengue(_fixture_router())
        self.assertEqual(dg.filter(pl.col("country_code") == "BRA").height, 2)  # duplicate merged, future row dropped
        self.assertEqual(dg.filter((pl.col("country_code") == "BRA") & (pl.col("period_start") == "2026-11-01"))["cases"].item(), 5642)
        ind = dg.filter(pl.col("country_code") == "IND").row(0, named=True)
        self.assertEqual((ind["cadence"], ind["period_end"]), ("month", "2026-02-28"))

        rki = fetch_rki_resp(_fixture_router())
        by = rki.filter((pl.col("dataset") == "flu_cases") & (pl.col("region_id") == "09"))
        self.assertEqual(sorted(by["age_group"].to_list()), ["all", "unknown"])
        self.assertEqual(by.filter(pl.col("age_group") == "all").row(0, named=True)["week_start"], "2026-11-23")  # Monday of ISO week 48
        self.assertEqual(rki.filter(pl.col("dataset") == "are_consultations")["region_id"].sort().to_list(), ["00", "09"])
        self.assertEqual(rki.filter(pl.col("dataset") == "rsv_cases")["age_group"].item(), "0-4")

        def broken(url, timeout):
            return "Woche\tRegion_Id\n2026-W48\t00\n".encode() if "robert-koch" in url else _fixture_router()(url, timeout)

        with self.assertRaises(RuntimeError):  # a changed table layout fails loudly instead of producing nothing
            fetch_rki_resp(broken)

    def test_flunet_positivity_uses_only_reports_with_a_tested_count(self):
        df = fetch_who_flunet(_fixture_router())
        nl = df.filter(pl.col("location_id") == "NL").row(0, named=True)
        # detection counts still include every source
        self.assertEqual(nl["inf_all"], 618 + 22 + 9)
        self.assertEqual(nl["rsv"], 105)
        # positivity pairs: sentinel only (non-sentinel has no denominator; NOTDEFINED has 9 positives of 5)
        self.assertEqual((nl["flu_pos_num"], nl["flu_pos_den"]), (22, 68))
        self.assertEqual((nl["rsv_pos_num"], nl["rsv_pos_den"]), (1, 68))
        for r in df.iter_rows(named=True):
            if r["flu_pos_den"]:
                self.assertLessEqual(r["flu_pos_num"], r["flu_pos_den"])
            if r["rsv_pos_den"]:
                self.assertLessEqual(r["rsv_pos_num"], r["rsv_pos_den"])

        store = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        store.refresh_sync(feed_ids=["who_flunet", "ecdc_erviss"], force=True)
        builder = BriefingBuilder(None, store)
        ext = builder._build_external_feeds_payload(_resolve_jurisdiction({"key": "NL", "geo_kind": "eu-countries"}))
        flu = next(e for e in ext["ecdc_surveillance"] if e["source"] == "WHO FluNet" and e["pathogen"] == "flu")
        self.assertAlmostEqual(flu["latest_value"], 32.35, places=2)  # 22 / 68, not 649 / 73
        self.assertAlmostEqual(ext["flu_subtypes"]["percent_positive"], 32.35, places=2)

    def test_flunet_cache_from_older_parser_is_conformed_then_refetched(self):
        store = BriefingFeedStore(self.data_dir, fetcher=_fixture_router())
        store.feeds_dir.mkdir(parents=True, exist_ok=True)
        old_cols = [c for c in FEED_SCHEMAS["who_flunet"] if not c.endswith(("_pos_num", "_pos_den"))]
        old = pl.DataFrame(
            [{c: (0 if FEED_SCHEMAS["who_flunet"][c] == pl.Int64 else "x") for c in old_cols} | {"location_id": "NL", "week_start": "2026-11-09", "inf_all": 649, "spec_processed": 73}],
            schema={c: FEED_SCHEMAS["who_flunet"][c] for c in old_cols},
        )
        old.write_parquet(store.feed_path("who_flunet"))
        store.meta_path.write_text(json.dumps({"feeds": {"who_flunet": {"fetched_epoch": time.time(), "fetched_at": "now", "rows": 1}}}))

        df = store.read_feed("who_flunet")
        self.assertIn("flu_pos_num", df.columns)
        self.assertIsNone(df["flu_pos_num"][0])
        self.assertTrue(store.get_status()["feeds"]["who_flunet"]["stale"])  # cached by the v1 parser

        st = store.refresh_sync(feed_ids=["who_flunet"], force=False)
        self.assertFalse(st["feeds"]["who_flunet"]["stale"])
        nl = store.read_feed("who_flunet").filter(pl.col("location_id") == "NL")
        self.assertEqual(nl["flu_pos_den"].item(), 68)

    def test_weekly_points_samples_daily_series_and_passes_weekly_through(self):
        start = date(2026, 9, 1)
        daily = [((start + timedelta(days=i)).isoformat(), float(i)) for i in range(60)]
        pts, was_daily = _weekly_points(reversed(daily), 16)
        self.assertTrue(was_daily)
        self.assertEqual(pts[-1], ("2026-10-30", 59.0))
        self.assertEqual(len(pts), 9)  # 60 days -> windows ending day 59, 52, ..., 3
        gaps = {(date.fromisoformat(b[0]) - date.fromisoformat(a[0])).days for a, b in zip(pts, pts[1:])}
        self.assertEqual(gaps, {7})
        self.assertEqual(len(_weekly_points(daily, 4)[0]), 4)

        # a missing stretch leaves a missing week rather than shifting the grid
        holed = [p for p in daily if not ("2026-10-17" <= p[0] <= "2026-10-23")]
        holed_dates = [d for d, _ in _weekly_points(holed, 16)[0]]
        self.assertNotIn("2026-10-23", holed_dates)
        self.assertIn("2026-10-16", holed_dates)

        weekly = [((start + timedelta(days=7 * i)).isoformat(), float(i)) for i in range(20)]
        wpts, w_daily = _weekly_points(weekly + [("bad", 1.0), ("2026-12-31", float("nan"))], 16)
        self.assertFalse(w_daily)
        self.assertEqual(wpts, weekly[-16:])
        self.assertEqual(_weekly_points([], 16), ([], False))

    def test_ukhsa_daily_covid_shown_week_over_week(self):
        base = _fixture_router()
        start = date(2026, 10, 1)

        def fetch(url, timeout):
            if "api.ukhsa-dashboard.data.gov.uk" in url and "COVID-19_testing_positivity7DayRolling" in url:
                if "year=2026" not in url:
                    return json.dumps({"results": []}).encode("utf-8")
                return json.dumps({"results": [
                    {"geography": "England", "date": (start + timedelta(days=i)).isoformat(), "metric_value": 2.0 + i * 0.1}
                    for i in range(60)
                ]}).encode("utf-8")
            return base(url, timeout)

        store = BriefingFeedStore(self.data_dir, fetcher=fetch)
        store.refresh_sync(feed_ids=["ukhsa_resp"], force=True)
        ext = BriefingBuilder(None, store)._build_external_feeds_payload(_resolve_jurisdiction({"key": "GB"}))
        covid = next(u for u in ext["ukhsa_positivity"] if u["pathogen"] == "covid-19")
        dates = [date.fromisoformat(p["date"]) for p in covid["series"]]
        self.assertEqual({(b - a).days for a, b in zip(dates, dates[1:])}, {7})
        self.assertEqual(len(dates), 9)
        self.assertEqual(covid["latest_date"], (start + timedelta(days=59)).isoformat())
        # week-over-week: 7.9 vs 7.2, not day-over-day 7.9 vs 7.8
        self.assertAlmostEqual(covid["pct_1wk"], round((7.9 - 7.2) / 7.2 * 100, 1), places=1)
        self.assertIn("7-day average", covid["geo_scope"])
        flu = next(u for u in ext["ukhsa_positivity"] if u["pathogen"] == "influenza")
        self.assertNotIn("7-day average", flu["geo_scope"])


if __name__ == "__main__":
    unittest.main()
