"""
The indicator store: every observed epidemiological series the app holds, in one shape.

    registry.py   pathogens, indicators and sources: the shared vocabulary
    places.py     the places table and code resolution
    schema.py     column contracts and the adapter helper
    adapters.py   briefing feeds, bundled surveillance files and hub truth, mapped onto the schema
    store.py      versioned snapshots, validation, revision tracking, the change log
    stats.py      per-series statistics computed at ingest
    search.py     search records and the in-memory entity index
"""
