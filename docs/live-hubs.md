# Live Hub Data & External Surveillance Feeds

viz connects to multiple public Hubverse repositories via **S3** and **GitHub** (configured in [remote/hubs.py](../remote/hubs.py)) as well as open public surveillance/genomic APIs used in Place-First Briefings.

## Built-in Public Hubs

Open **⋯ → Data sources** in the top-right bar to browse, inspect, sync, or toggle any provider:

| Hub | Source | Geography | Output Types |
| :--- | :--- | :--- | :--- |
| **CDC FluSight** | S3 `cdcepi-flusight-forecast-hub` | US National + States/Territories | `quantile`, `pmf`, `sample` |
| **Flu MetroCast** | GitHub `reichlab/flu-metrocast` | US Sub-state / 95 HSAs & States | `quantile`, `sample` |
| **US COVID-19 Forecast Hub** | S3 `covid19-forecast-hub` | US National + States/Territories | `quantile`, `sample` |
| **US RSV Forecast Hub** | S3 `rsv-forecast-hub` | US National + States/Territories | `quantile`, `sample` |
| **RespiCast Syndromic (ILI/ARI)** | GitHub `european-modelling-hubs/RespiCast-SyndromicIndicators` (+ 2023–24 Flu/ARI archives) | EU/EEA + UK countries | `quantile` |
| **RespiCast COVID-19** | GitHub `european-modelling-hubs/RespiCast-Covid19` | EU/EEA + UK countries | `quantile` |

Additional public Hubverse S3 buckets or GitHub `owner/repo` repositories can be added from **Data sources** in `local` mode.

### Sync & Storage Behavior
- **On-demand & incremental:** Nothing downloads until you press *Sync* (or *Check*). Only upstream changes (matching ETag / git tree SHA) are pulled per season.
- **Validation:** Schema drift, crossing quantiles, negative counts, unknown locations, and duplicate rows are normalized and surfaced under **⋯ → Warnings**. Unreadable files are skipped without corrupting the store.
- **Truth reconciliation:** Oracle outputs and target time series are merged across available vintages so the chart displays continuous history while *Pending truth* marks rounds whose target weeks are not yet reported.
- **Cache paths:** Synced forecasts live under `.cache/remote/<hub_id>/`, with per-model Parquet caches in `.cache/models/` (or `.cache/remote_cache/` when run standalone).

## External Briefing Surveillance & Virology Feeds

Briefings ([core/briefing_feeds.py](../core/briefing_feeds.py)) fetch unauthenticated open feeds asynchronously on demand via **Refresh feeds** and persist Parquet tables under `.cache/briefings/`:

- **US Feeds:** CDC NWSS Wastewater (`cdc_nwss`), CDC CFA $R_t$ (`cdc_cfa_rt`), CDC NSSP ED Visits (`cdc_nssp_ed`), CDC NREVSS Lab Positivity (`cdc_nrevss`), CMU Delphi FluView Clinical (`delphi_fluview`).
- **European & UK Feeds:** ECDC ERVISS Weekly Surveillance CSVs (`ecdc_erviss`: `sentinelTestsDetectionsPositivity.csv`, `ILIARIRates.csv`, `SARIRates.csv`), WHO RespiMart FluNet (`who_flunet`), and UKHSA Respiratory PCR Positivity (`ukhsa_resp`).
- **Global & National Feeds (indicator store only):** WHO FluID ILI/ARI/SARI by age group with WHO's qualitative intensity, trend, spread and impact (`who_fluid`), WHO Global Dengue Surveillance (`who_dengue`), and Robert Koch Institute notified influenza/RSV and ARE consultation incidence for Germany and its 16 states (`rki_resp`, CC BY 4.0), CDC NNDSS weekly cases of about 120 notifiable diseases by state (`cdc_nndss`), WHO provisional monthly measles and rubella by country (`who_measles`), InfoDengue dengue and chikungunya notifications, nowcasts, Rt and alert levels for Brazil's ~340 cities of 100,000+ people (`infodengue_br`), CDC NHSN hospital respiratory data: COVID-19, flu and RSV admissions by age, inpatients, ICU patients and share of beds by state (`cdc_nhsn_hrd`), CDC RESP-NET hospitalization rates by catchment and age (`cdc_respnet`), CDC targeted wastewater detections for measles, avian influenza A(H5) and mpox as a share of sites by state (`cdc_ww_targeted`), WHO Global Health Observatory annual reported cases, TB/malaria/HIV estimates and vaccination coverage by country (`who_gho`), PHAC respiratory virus tests and detections by Canadian province and region (`phac_rvdss`), WHO weekly COVID-19 cases and deaths by country (`who_covid`), CDC NCHS provisional weekly deaths from COVID-19, influenza, pneumonia and all causes by state (`nchs_deaths`), Réseau Sentinelles GP consultation incidence for ILI, ARI, chickenpox and acute diarrhoea in France by former region (`sentinelles_fr`; sentiweb allows 15 requests per 10 minutes and a refresh uses 8), Swiss FOPH notifications by canton plus Sentinella ILI and Lyme consultations (`foph_ch`), the UKHSA dashboard for England and its nine regions: positivity for seven respiratory viruses, flu and RSV hospital and ICU admission rates by age, COVID-19 deaths, measles, scarlet fever and iGAS (`ukhsa_more`, OGL v3.0), Hong Kong CHP Flu Express weekly indicators and monthly notifications of about 60 diseases since 2010 (`chp_hk`), CDC FluVaxView seasonal flu vaccination coverage by state, HHS region and age (`cdc_fluvax`), Public Health Scotland weekly cases, admissions, positivity, ICU admissions and inpatients for eleven respiratory pathogens by NHS board and age (`phs_scot`, OGL v3.0), and Japan's weekly IDWR by prefecture: sentinel reports with cases per sentinel for about twenty diseases, acute respiratory infection, and about ninety notifiable diseases (`jihs_idwr`). Briefings do not display these yet.

  Several sources serve only a rolling window (InfoDengue, NNDSS, WHO FluID, CDC targeted wastewater, PHAC's current season). For these feeds (`accumulate` in `FEED_SPECS`), a refresh keeps cached rows older than the new pull, so history builds up past the window. Rows inside the window always come from the new pull. Bumping a feed's `version` starts its history over. Japan's IDWR is one CSV per table and week, so it goes further: its first refresh backfills from 2023 (about 500 small requests), and later refreshes fetch only the last eight weeks before the cached latest week (`_FEED_INCREMENTAL`), with the older history carried over the same way.
- **Genomic Clades:** Nextstrain North America & Europe Auspice v2 frequencies (`nextstrain_clades`) for Influenza A(H3N2), A(H1N1)pdm09, and SARS-CoV-2, alongside Northern Hemisphere WHO/FDA reference vaccine compositions. Influenza clade frequencies come from Nextstrain builds of GISAID data, whose terms bar redistribution, so they appear only in the briefing, linked to Nextstrain, and are kept out of the indicator store and its API; SARS-CoV-2 clades come from open GenBank builds and are in both.
