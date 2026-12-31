# NightCrate Database Schema

**NightCrate version:** 0.56.0

Complete schema including existing tables and v0.8.0 equipment tables (revised design). All table names use singular form. Broken into logical groups for readability.

Authoritative source: `DB_SCHEMA_DDL.sql`

---

## 1. Existing Tables

```mermaid
erDiagram
    setting {
        INTEGER id PK "CHECK (id = 1)"
        TEXT data "JSON-serialized settings"
    }

    recent_file {
        INTEGER id PK
        TEXT path UK
        TEXT opened_at
    }

    aberration_analysis {
        INTEGER id PK
        TEXT file_path
        INTEGER source_size
        INTEGER source_mtime_ns
        TEXT project_identity "Nullable JSON manifest, index and backing file identity"
        INTEGER hdu
        TEXT created_at
        INTEGER image_width
        INTEGER image_height
        TEXT settings_json
        INTEGER star_count
        REAL median_fwhm
        REAL median_hfr
        REAL median_eccentricity
    }

    aberration_star {
        INTEGER id PK
        INTEGER analysis_id FK
        REAL x
        REAL y
        REAL fwhm
        REAL hfr
        REAL eccentricity
        REAL elongation_angle_deg
        REAL peak_adu
        REAL flux
        REAL snr
        REAL semi_major
        REAL semi_minor
    }

    aberration_analysis ||--o{ aberration_star : "has stars"
```

---

## 2. Lookup / Reference Tables

Shared reference data. All carry seed tracking columns (`created_at`, `updated_at`, `active`, `source`, `seed_key`, `seed_hash`) — omitted from diagram for readability.

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
        TEXT website
        TEXT notes
    }

    optical_design {
        INTEGER id PK
        TEXT name UK
        TEXT description
    }

    mount_type {
        INTEGER id PK
        TEXT name UK
        TEXT description
    }

    connection_interface {
        INTEGER id PK
        TEXT name UK
        TEXT category "CHECK: data, control, power, wireless"
        TEXT notes
    }

    connector_size {
        INTEGER id PK
        TEXT name UK "M54, M48, T2, 2 inch, etc."
        REAL diameter_mm
        TEXT notes
    }

    filter_size {
        INTEGER id PK
        TEXT name UK "1.25 inch, 2 inch, 36mm, 50mm"
        TEXT description
    }

    computer_type {
        INTEGER id PK
        TEXT name UK "imaging, processing, control, general"
        TEXT description
    }

    filter_type {
        INTEGER id PK
        TEXT name UK "CHECK: 9 closed values"
        TEXT description
    }

    seed_loader_meta {
        TEXT key PK
        TEXT value
    }
```

`filter_type.name` is user-extensible (no CHECK constraint). Seed values: `luminance`, `broadband_color`, `narrowband_single`, `narrowband_dual`, `narrowband_tri`, `uv_ir_cut`, `light_pollution`, `neutral_density`, `other`.

---

## 3. Sensor

Sensor models shared across cameras. Many cameras use the same sensor (e.g., IMX571).

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    sensor {
        INTEGER id PK
        INTEGER manufacturer_id FK
        TEXT model_name
        TEXT sensor_type "CHECK: mono, color"
        REAL pixel_size_um "CHECK > 0"
        INTEGER resolution_x "CHECK > 0"
        INTEGER resolution_y "CHECK > 0"
        REAL sensor_width_mm
        REAL sensor_height_mm
        INTEGER adc_bit_depth
        REAL full_well_capacity_ke
        REAL read_noise_low_gain_e
        REAL read_noise_high_gain_e
        REAL peak_qe_pct
        REAL peak_qe_wavelength_nm
        TEXT bayer_pattern "CHECK: RGGB, GRBG, GBRG, BGGR or NULL"
        INTEGER dual_gain "boolean"
        INTEGER hcg_threshold_gain
        TEXT notes
    }

    manufacturer ||--o{ sensor : "makes"
```

Constraint: `mono` sensors must have `bayer_pattern IS NULL`; `color` sensors must have `bayer_pattern IS NOT NULL`.

---

## 4. Camera

Imaging cameras reference sensor, manufacturer, connector size. Connection interfaces via junction table. USB hub modeled as boolean + optional interface FK.

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    sensor {
        INTEGER id PK
        TEXT model_name
    }

    connector_size {
        INTEGER id PK
        TEXT name UK
    }

    connection_interface {
        INTEGER id PK
        TEXT name UK
    }

    camera {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER sensor_id FK
        INTEGER guide_sensor_id FK "optional guide sensor"
        INTEGER connector_size_id FK "native connector"
        TEXT model_name
        INTEGER cooled "boolean"
        REAL cooling_delta_c
        REAL back_focus_mm
        REAL weight_g
        INTEGER tilt_adapter "boolean"
        INTEGER has_usb_hub "boolean"
        INTEGER usb_hub_interface_id FK "connection_interface"
        INTEGER unity_gain
        TEXT notes
    }

    camera_interface {
        INTEGER camera_id FK
        INTEGER interface_id FK
    }

    manufacturer ||--o{ camera : "makes"
    sensor ||--o{ camera : "used in"
    sensor ||--o{ camera : "guide sensor"
    connector_size ||--o{ camera : "native connector"
    connection_interface ||--o{ camera : "usb hub type"
    camera ||--o{ camera_interface : "connects via"
    connection_interface ||--o{ camera_interface : "used by"
```

---

## 5. Telescope and Configuration

Base OTA carries only identity — aperture, optical design. All focal length/ratio/back_focus data lives on `telescope_configuration`. Every telescope must have at least one config with `is_native=1` (enforced by partial unique index).

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    optical_design {
        INTEGER id PK
        TEXT name UK
    }

    connector_size {
        INTEGER id PK
        TEXT name UK
    }

    telescope {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER optical_design_id FK
        TEXT model_name
        REAL aperture_mm "CHECK > 0"
        REAL image_circle_mm
        REAL weight_kg
        REAL obstruction_pct
        TEXT notes
    }

    telescope_connector {
        INTEGER telescope_id FK
        INTEGER connector_size_id FK
    }

    telescope_configuration {
        INTEGER id PK
        INTEGER telescope_id FK
        TEXT config_name "Native, 0.7x Reducer, etc."
        TEXT accessory_name
        REAL reduction_factor "CHECK > 0, default 1.0"
        REAL effective_focal_length_mm "CHECK > 0"
        REAL effective_focal_ratio "CHECK > 0"
        REAL effective_image_circle_mm
        REAL effective_back_focus_mm
        INTEGER is_native "boolean, partial unique per telescope"
        TEXT notes
    }

    manufacturer ||--o{ telescope : "makes"
    optical_design ||--o{ telescope : "design type"
    telescope ||--o{ telescope_connector : "has connectors"
    connector_size ||--o{ telescope_connector : "size"
    telescope ||--o{ telescope_configuration : "has configs"
```

---

## 6. Filter and Passbands

`filter_type` describes the filter's role (narrowband_single, broadband_color, etc.). Wavelength data lives on `filter_passband` — one row for single-band, two for dual-band, three for tri-band.

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    filter_type {
        INTEGER id PK
        TEXT name UK "CHECK: 9 closed values"
    }

    filter_size {
        INTEGER id PK
        TEXT name UK
    }

    filter {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER filter_type_id FK
        INTEGER filter_size_id FK
        TEXT model_name
        REAL peak_transmission_pct
        REAL mounted_thickness_mm
        TEXT notes
    }

    filter_passband {
        INTEGER id PK
        INTEGER filter_id FK
        TEXT line_name "CHECK: Ha, Hb, Oiii, Sii, etc."
        REAL central_wavelength_nm "CHECK > 0"
        REAL bandwidth_nm "CHECK > 0"
        REAL peak_transmission_pct
    }

    manufacturer ||--o{ filter : "makes"
    filter_type ||--o{ filter : "role"
    filter_size ||--o{ filter : "sized as"
    filter ||--o{ filter_passband : "has passbands"
```

`filter_passband.line_name` CHECK: `Ha`, `Hb`, `Oiii`, `Sii`, `Nii`, `OI`, `Lum`, `R`, `G`, `B`, `UVIR`, `LP`, `ND`, `other`.

---

## 7. Mount

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    mount_type {
        INTEGER id PK
        TEXT name UK
    }

    connection_interface {
        INTEGER id PK
        TEXT name UK
    }

    mount {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER mount_type_id FK
        TEXT model_name
        REAL payload_capacity_kg
        REAL payload_capacity_with_cw_kg
        REAL mount_weight_kg
        INTEGER counterweight_required "boolean"
        INTEGER goto_capable "boolean, default 1"
        REAL periodic_error_arcsec
        TEXT drive_type
        REAL worm_period_seconds
        TEXT notes
    }

    mount_interface {
        INTEGER mount_id FK
        INTEGER interface_id FK
    }

    manufacturer ||--o{ mount : "makes"
    mount_type ||--o{ mount : "type of"
    mount ||--o{ mount_interface : "connects via"
    connection_interface ||--o{ mount_interface : "used by"
```

---

## 8. Focuser

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    connection_interface {
        INTEGER id PK
        TEXT name UK
    }

    focuser {
        INTEGER id PK
        INTEGER manufacturer_id FK
        TEXT model_name
        INTEGER motorized "boolean, default 1"
        REAL travel_range_mm
        REAL step_size_um
        INTEGER total_steps
        INTEGER temperature_compensation "boolean"
        INTEGER backlash_steps
        TEXT notes
    }

    focuser_interface {
        INTEGER focuser_id FK
        INTEGER interface_id FK
    }

    manufacturer ||--o{ focuser : "makes"
    focuser ||--o{ focuser_interface : "connects via"
    connection_interface ||--o{ focuser_interface : "used by"
```

---

## 9. Filter Wheel

Connectors on both sides (camera side and telescope side). Accepts a specific filter size.

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    connector_size {
        INTEGER id PK
        TEXT name UK
    }

    filter_size {
        INTEGER id PK
        TEXT name UK
    }

    connection_interface {
        INTEGER id PK
        TEXT name UK
    }

    filter_wheel {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER filter_size_id FK
        INTEGER camera_side_connector_id FK "connector_size"
        INTEGER telescope_side_connector_id FK "connector_size"
        TEXT model_name
        INTEGER num_positions "CHECK > 0"
        REAL back_focus_contribution_mm
        TEXT notes
    }

    filter_wheel_interface {
        INTEGER filter_wheel_id FK
        INTEGER interface_id FK
    }

    manufacturer ||--o{ filter_wheel : "makes"
    filter_size ||--o{ filter_wheel : "accepts size"
    connector_size ||--o{ filter_wheel : "camera side"
    connector_size ||--o{ filter_wheel : "telescope side"
    filter_wheel ||--o{ filter_wheel_interface : "connects via"
    connection_interface ||--o{ filter_wheel_interface : "used by"
```

---

## 10. Guiding Equipment (OAG, Guide Scope)

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    connector_size {
        INTEGER id PK
        TEXT name UK
    }

    oag {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER imaging_side_connector_id FK "connector_size"
        INTEGER guide_camera_connector_id FK "connector_size"
        TEXT model_name
        REAL prism_size_mm
        REAL back_focus_contribution_mm
        REAL weight_g
        TEXT notes
    }

    guide_scope {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER guide_camera_connector_id FK "connector_size"
        TEXT model_name
        REAL aperture_mm
        REAL focal_length_mm
        REAL weight_g
        TEXT notes
    }

    manufacturer ||--o{ oag : "makes"
    connector_size ||--o{ oag : "imaging side"
    connector_size ||--o{ oag : "guide camera side"
    manufacturer ||--o{ guide_scope : "makes"
    connector_size ||--o{ guide_scope : "guide camera side"
```

---

## 11. Computing and Software

`software.developer` replaced by `software.manufacturer_id` FK. Software category is a CHECK constraint.

```mermaid
erDiagram
    manufacturer {
        INTEGER id PK
        TEXT name UK
    }

    computer_type {
        INTEGER id PK
        TEXT name UK
    }

    computer {
        INTEGER id PK
        INTEGER manufacturer_id FK
        INTEGER computer_type_id FK
        TEXT model_name
        TEXT notes
    }

    software {
        INTEGER id PK
        INTEGER manufacturer_id FK
        TEXT name
        TEXT category "CHECK: capture, guiding, processing, etc."
        TEXT website
        TEXT notes
    }

    software_version {
        INTEGER id PK
        INTEGER software_id FK "CASCADE"
        TEXT version "1-50 chars, UNIQUE per program"
    }

    project_software {
        INTEGER id PK
        INTEGER project_id FK "CASCADE"
        INTEGER software_id FK
        INTEGER software_version_id FK "nullable; (version, program) composite FK"
        INTEGER sort_order
    }

    manufacturer ||--o{ computer : "makes"
    computer_type ||--o{ computer : "type of"
    manufacturer ||--o{ software : "develops"
    software ||--o{ software_version : "has"
    software ||--o{ project_software : "used on"
    software_version ||--o{ project_software : "optional version"
```

`software_version` and `project_software` (v0.47.0) are user data, never
seeded. A version a project uses can't be deleted (no `ON DELETE` on the
composite foreign key), and `project_software` allows one program twice only
with different versions: `UNIQUE (project_id, software_id,
software_version_id)` plus a partial unique index for the NULL version.

---

## 12. Global Columns (on every equipment and lookup table)

Omitted from diagrams for readability. Every seedable table carries:

| Column | Type | Purpose |
|--------|------|---------|
| `created_at` | TEXT DEFAULT datetime('now') | Row creation timestamp |
| `updated_at` | TEXT DEFAULT datetime('now') | Last modification (auto-updated via trigger) |
| `active` | INTEGER DEFAULT 1 CHECK (0,1) | Soft retirement — 0 hides from dropdowns, preserves historical references |
| `source` | TEXT DEFAULT 'user' CHECK ('seed','user') | Whether row came from seed data or user |
| `seed_key` | TEXT (partial unique index) | Stable identifier for seed loader matching |
| `seed_hash` | TEXT | SHA-256 of seed-originated fields for change detection |

---

## 13. Imaging Core (v0.40.0)

The Sessions / Sub-Frames / Ingest schema (migration 0037). `sub_frame` is the core atom — lights, darks, flats, and bias all share it, distinguished by `frame_type`. `session` is the ingest's per-observing-night grouping (distinct from `project_session` of migration 0035, which is the user-facing capture batch). Several tables (`session_log_file`, `session_event`, `autofocus_run`, `guiding_log_file`, `guiding_sample`, `dither_event`) are created EMPTY here and populated by later versions (v0.43/0.44). `project` also gains a nullable `cover_sub_frame_id INTEGER REFERENCES sub_frame(id)`. **Migration 0040 reworked ownership:** `sub_frame`, `processed_image`, and `file_location` each gained `project_id NOT NULL` (CASCADE) and per-project identity (`UNIQUE(project_id, content_hash)` / `UNIQUE(project_id, path)`) — each project owns its own row for a file; the same physical file cataloged into two projects is two independent rows. **Migration 0043 (v0.41.1)** ALTER-adds `frame_type_source` / `project_target_source` (`auto`|`user`, default `auto`) so a hand-corrected frame type or target survives every re-scan; **migration 0074 (v0.54.1)** removed the per-frame and per-folder target. **Migrations 0044–0046 (v0.41.1)** removed automatic equipment identification: 0044 cleared every equipment FK, 0045 dropped migration 0041's `rig_source` / `camera_source` / `filter_source` along with the four alias/observation tables, and **0046** dropped the equipment FK columns themselves (all but `rig_id`) plus `integration_time_per_project_filter`, rebuilt the calibration views on header facts, and added **`project_source_folder.rig_id`** — the user-declared rig tag that frames inherit, sessions key on, and calibration matching scopes to. **Migration 0055 (v0.41.3)** ALTER-adds `sub_frame.quality_analyzed_at` / `quality_status` (`ok`|`no_stars`|`unreadable`) / `quality_error`, so the analyze pass knows what it has measured — `hfr IS NULL` cannot serve, because a successfully analyzed calibration frame has no HFR. **Migration 0057 (v0.41.5)** rebuilds `weather_cache` to widen its `source` CHECK with `cloud_models` — the second Open-Meteo response, holding multi-model cloud cover (SQLite cannot ALTER a CHECK in place, so the table is rebuilt and existing rows carried over). **Migration 0056 (v0.41.3)** ALTER-added `project_source_folder.project_target_id`, a per-folder target that lights inherited; **migration 0074 (v0.54.1)** removed it again, with `sub_frame.project_target_id` / `project_target_source`, because nothing used it. `services/ingest_sessions.py:assign_rigs_and_sessions` owns rig and session. **Migration 0072 (v0.50.0)** adds `uncataloged_file`: the files a scan could list but not catalog, one row per (project, path). See [v0.50.0](#v0500--files-a-scan-couldnt-catalog-migration-0072).

```mermaid
erDiagram
    project {
        INTEGER id PK
        INTEGER cover_sub_frame_id FK "v0.40.0 ALTER, nullable"
    }

    ingestion_run {
        INTEGER id PK
        INTEGER project_id FK
        TEXT source_path
        TEXT mode "CHECK: catalog_in_place, copy_and_organize, reparse"
        TEXT status "CHECK: running, completed, failed, cancelled"
        INTEGER files_scanned
        INTEGER subs_inserted
        TEXT started_at
        TEXT finished_at
    }

    uncataloged_file {
        INTEGER id PK
        INTEGER project_id FK
        TEXT path "UNIQUE(project_id, path)"
        TEXT reason "CHECK: damaged, unsupported, unreadable"
        TEXT message
        INTEGER run_id FK "SET NULL"
        TEXT detected_at "UTC"
    }

    session {
        INTEGER id PK
        INTEGER project_id FK
        INTEGER rig_id FK
        TEXT start_utc
        TEXT end_utc
        REAL latitude "CHECK -90..90"
        REAL longitude "CHECK -180..180"
        INTEGER bortle_class "CHECK 1..9"
    }

    processed_image {
        INTEGER id PK
        INTEGER project_id FK "NOT NULL, owns the row"
        TEXT content_hash "UNIQUE(project_id, content_hash)"
        TEXT image_kind "CHECK: master, stack, processed, other"
        TEXT frame_type "CHECK: light, dark, flat, bias, dark_flat, unknown"
        INTEGER filter_id FK
        TEXT line_name "CHECK: 15 bandpass values"
        INTEGER camera_id FK
        INTEGER ingestion_run_id FK
    }

    sub_frame {
        INTEGER id PK
        INTEGER project_id FK "NOT NULL, owns the row"
        TEXT content_hash "SHA-256; UNIQUE(project_id, content_hash)"
        INTEGER session_id FK "SET NULL"
        INTEGER rig_id FK
        INTEGER ingestion_run_id FK "SET NULL"
        TEXT frame_type "CHECK: light, dark, flat, bias, dark_flat, unknown"
        INTEGER accepted "CHECK 0/1"
        TEXT frame_type_source "CHECK: auto, user (v0.41.1)"
        TEXT frame_type_basis "header, sky, file_name, folder_name (v0.55.0)"
        REAL exposure_seconds "CHECK >= 0"
        REAL gain
        INTEGER iso "raw frames (v0.55.0)"
        REAL set_temp_c
        TEXT date_obs_utc "NOT NULL"
        TEXT date_obs_source "header ... file_time (v0.55.0)"
        TEXT object_hint
        TEXT filter_name_hint
        TEXT filter_name_source "CHECK: auto, user (v0.55.0)"
        TEXT quality_units "adu, float (v0.55.0)"
    }

    file_location {
        INTEGER id PK
        INTEGER project_id FK "NOT NULL, owns the row"
        TEXT path "UNIQUE(project_id, path)"
        TEXT category "CHECK: sub_frame, processed, pxiproject, log, other"
        INTEGER sub_frame_id FK "CASCADE"
        INTEGER processed_image_id FK "CASCADE"
        TEXT path_type "CHECK: original, working_copy, archive, ..."
        TEXT file_hash
        TEXT last_verified_status "CHECK: ok, missing, hash_mismatch, unreadable"
    }

    project ||--o{ uncataloged_file : "could not catalog"
    ingestion_run ||--o{ uncataloged_file : "detected in"

    session_log_file {
        INTEGER id PK
        INTEGER session_id FK
        TEXT file_hash UK
        TEXT source "CHECK: nina, asiair, phd2, other"
        TEXT parse_status "CHECK: pending, parsed, failed, partial"
    }

    session_event {
        INTEGER id PK
        INTEGER session_id FK
        TEXT event_utc
        TEXT event_type "CHECK: 22 values"
        INTEGER related_sub_frame_id FK "SET NULL"
        INTEGER related_filter_id FK
    }

    autofocus_run {
        INTEGER id PK
        INTEGER session_id FK
        INTEGER filter_id FK
        INTEGER focuser_id FK
        REAL final_hfr
        TEXT source "CHECK: nina, asiair, manual, other"
    }

    guiding_log_file {
        INTEGER id PK
        INTEGER session_id FK
        TEXT file_hash UK
        INTEGER guide_camera_id FK
        INTEGER guide_scope_id FK
        INTEGER oag_id FK
        TEXT parse_status "CHECK: pending, parsed, failed, partial"
    }

    guiding_sample {
        INTEGER id PK
        INTEGER guiding_log_file_id FK "CASCADE"
        TEXT sample_utc
        REAL ra_error_arcsec
        REAL dec_error_arcsec
        REAL snr
    }

    dither_event {
        INTEGER id PK
        INTEGER guiding_log_file_id FK "CASCADE"
        TEXT dither_utc
        INTEGER settle_failed "CHECK 0/1"
    }

    project_source_folder {
        INTEGER id PK
        INTEGER project_id FK "CASCADE"
        TEXT path
        INTEGER is_primary "CHECK 0/1, one primary per project"
    }

    project ||--o{ ingestion_run : "ingested in"
    project ||--o{ session : "has"
    project ||--o{ processed_image : "has"
    project ||--o{ project_source_folder : "binds"
    rig ||--o{ session : "captured on"
    ingestion_run ||--o{ sub_frame : "produces"
    ingestion_run ||--o{ processed_image : "produces"
    session ||--o{ sub_frame : "groups"
    project_target ||--o{ sub_frame : "targets"
    sub_frame ||--o{ file_location : "located at"
    processed_image ||--o{ file_location : "located at"
    session ||--o{ session_log_file : "logged by"
    session ||--o{ session_event : "timeline"
    sub_frame ||--o{ session_event : "related to"
    session ||--o{ autofocus_run : "focused via"
    session ||--o{ guiding_log_file : "guided by"
    guiding_log_file ||--o{ guiding_sample : "samples"
    guiding_log_file ||--o{ dither_event : "dithers"
```

In addition, the migration creates calibration-matching and integration **views** (not tables): `matching_darks`, `matching_flats`, `matching_bias`, `calibration_coverage`, and `session_summary`. In v0.41.1 `project_filter_goal_progress` was dropped with the goals feature and `integration_time_per_project_filter` was dropped in migration 0046 (integration's single source of truth is now the derived `project_session` rows); the four calibration views were **rebuilt** by 0046 on header facts scoped to project + rig. See the Table Summary below and `DB_SCHEMA_DDL.sql` for the full definitions.

---

## Table Summary

### Existing Tables (v0.1.0–v0.7.0)

| Table | Purpose |
|-------|---------|
| `setting` | Single-row JSON application settings |
| `recent_file` | Recently opened file paths with timestamps |
| `aberration_analysis` | Cached star detection results per image |
| `aberration_star` | Individual star measurements linked to analysis |

### v0.8.0 — Lookup / Reference (9 + 1 meta)

| Table | Purpose |
|-------|---------|
| `manufacturer` | Brands — referenced by all equipment types |
| `optical_design` | Telescope optical types (SCT, APO, RC, etc.) |
| `mount_type` | Mount classifications (GEM, Harmonic EQ, etc.) |
| `connection_interface` | USB 2.0, WiFi, ST-4, etc. (with category) |
| `connector_size` | M54, M48, T2, 2 inch, etc. (with diameter_mm) |
| `filter_size` | 1.25", 2", 36mm, 50mm |
| `computer_type` | imaging, processing, control, general |
| `filter_type` | Closed vocabulary: 9 filter role values |
| `seed_loader_meta` | Key/value store for seed loader state |

### v0.8.0 — Equipment (11)

| Table | Purpose |
|-------|---------|
| `sensor` | Camera sensor models with specs |
| `camera` | Imaging cameras — refs sensor, manufacturer, connector |
| `telescope` | OTAs — identity only (aperture, design). No focal length. |
| `telescope_configuration` | Focal length/ratio/back_focus per reducer/extender variant |
| `filter` | Physical filters — refs filter_type, manufacturer, size |
| `filter_passband` | Wavelength bands per physical filter (1 for single, 2+ for dual/tri) |
| `mount` | Tracking mounts |
| `focuser` | Motorized/manual focusers |
| `filter_wheel` | Filter wheel housings with connectors on both sides |
| `oag` | Off-axis guiders |
| `guide_scope` | Guide scopes |
| `computer` | Imaging/processing computers |
| `software` | Applications (capture, guiding, processing, etc.) |

### v0.8.0 — Junction (5)

| Table | Purpose |
|-------|---------|
| `camera_interface` | Camera ↔ connection interface |
| `telescope_connector` | Telescope ↔ connector size |
| `mount_interface` | Mount ↔ connection interface |
| `focuser_interface` | Focuser ↔ connection interface |
| `filter_wheel_interface` | Filter wheel ↔ connection interface |

### v0.8.0 — FITS Alias (4)

| Table | Purpose |
|-------|---------|

### v0.8.0 — Views (1)

| View | Purpose |
|------|---------|
| `filter_summary` | Aggregated filter + type + passbands with GROUP_CONCAT |

### Weather & Location Tables

| Table | Purpose |
|-------|---------|
| `location` | User-defined observing locations (lat/lon, elevation, display timezone, geo_timezone, Bortle, SQM, typical_seeing_low_arcsec, typical_seeing_high_arcsec). Soft-delete via `active=0` (migration 0012) — pre-empts future session-ingestion references. |
| `location_imaging_rules` | Typed personal imaging-verdict rules saved 1:1 per location, including at-least clear share, one precipitation-chance limit, amount threshold, main/any-model precipitation selection, and the cloud forecasts used (ECMWF/GFS/ICON flags, a preferred model that must be ticked, and majority or Uncertain on disagreement). `location_id` is both the primary key and an `ON DELETE CASCADE` foreign key to `location`; no row means the default preset is in use. |
| `weather_cache` | Cached API responses with TTL-based expiry. The `source` CHECK allows `forecast`, `archive`, `openmeteo_aq`, `ecmwf_pwv`, `cloud_models`, and paired `model_meta`. |

### v0.12.0 — Rigs (3 tables + 1 view)

| Table / View | Purpose |
|--------------|---------|
| `rig` | User-composed imaging rig: one `telescope_configuration_id` + one `camera_id` required; optional `mount_id`, `focuser_id`, `filter_wheel_id`, `single_filter_id`, `oag_id`, `guide_scope_id`, `guide_camera_id`, `computer_id`. Default-rig flag with single-active enforcement at the API layer. Soft delete via `active=0`. |
| `rig_filter_slot` | Filter wheel slot assignments (rig_id, slot_number, filter_id). `UNIQUE(rig_id, slot_number)`. Validated at API layer against `filter_wheel.num_positions`. |
| `rig_software` | Junction table: many-to-many between rigs and software packages (e.g. NINA + PHD2 + ASIAIR on the same rig). Primary key `(rig_id, software_id)`. |
| `rig_summary` (view) | Joins rig with equipment to expose headline specs and equipment names for list rendering. Includes `telescope_id` (added in migration 0010), guide camera sensor fields for calculator consumption, and `sensor_adc_bit_depth` (added in migration 0013) for the File Size calculator's auto-populate-from-rig flow. |

### v0.12.0 — "My Equipment" flag

`is_mine INTEGER NOT NULL DEFAULT 0 CHECK(is_mine IN (0,1))` added to 10 owned equipment tables (`camera`, `telescope`, `filter`, `mount`, `focuser`, `filter_wheel`, `oag`, `guide_scope`, `computer`, `software`) with a partial index `idx_<table>_mine ON <table>(is_mine) WHERE is_mine = 1` on each. Sensors, lookup tables, junction tables, and child tables are not touched — sensors aren't owned standalone. The flag is not tracked by the seed loader's hash contract, so marking a seeded item as mine does not trigger re-seed.

### v0.13.0 — Custom Horizons (2 tables)

| Table | Purpose |
|-------|---------|
| `location_horizon` | **Multi-horizon per location (v0.19.0).** 1:N with `location` (no UNIQUE on location_id). Columns: `id`, `location_id` (FK CASCADE), `name`, `type` (`'custom'` or `'artificial'`, CHECK), `flat_altitude_deg` (NOT NULL when artificial, in `[-5, 90]`; NULL for custom), `source` (`'imported'|'drawn'|NULL`, only meaningful for custom), `source_filename`, `notes`, `is_default`, `created_at`, `updated_at`. Partial unique index `(location_id) WHERE is_default=1` enforces exactly-one-default per location. Partial unique index `(location_id) WHERE type='custom'` enforces at-most-one-custom. `UNIQUE(location_id, name)`. Reshaped in migration 0021 (`0014` created the original 1:1 table; `0021` drops + recreates it preserving data and seeds a `0° flat` artificial default for every location that had no horizon). |
| `location_horizon_point` | `(azimuth_deg, altitude_deg)` points for **custom** horizons only. Composite PK on `(horizon_id, azimuth_deg)`. CHECK on `azimuth_deg ∈ [0, 360)` and `altitude_deg ∈ [-5, 90]`. Points cascade-delete with the horizon. Index on `(horizon_id, azimuth_deg)` for ordered fetch. Recreated by migration 0021 with an FK that points at the new `location_horizon` (the original FK was rewritten by SQLite's ALTER-RENAME to reference the legacy table and would have been invalidated). |

### v0.14.0 — DSO Catalog (3 tables)

| Table | Purpose |
|-------|---------|
| `dso_catalog_source` | Loader registry — one row per source file. Carries `file_hash` (sha256 used for idempotent reload and `''` as the persisted “due again” sentinel), `category` CHECK ∈ `{'openngc','vizier','nightcrate','wikidata'}` (widened in migration 0022), version, source URL, license, attribution, row_count. **v0.42.0 (migration 0063):** `keys_assigned` records completion of the one-time legacy identity pass independently of whether unmatched keyless rows remain. |
| `dso` | Canonical DSO row. Denormalized `primary_designation` drives display. Closed CHECK vocabulary on `obj_type` (22 values since migration 0066, including the `'Other'` escape hatch that preserves the upstream code in `raw_obj_type`). Coordinates (J2000), geometry, photometry (B/V/J/H/K + surface brightness), morphology (Hubble type, z, radial velocity, proper motion), planetary-nebula central-star columns, `raw_other_id` verbatim for future re-parse, editorial placeholders (`popularity_rank`, `difficulty`, `recommended_filter_id` FK → `filter`) unused in this pass. Indexes on `obj_type`, `constellation`, `primary_designation`, `source_catalog_id`. `updated_at` trigger. **v0.15.0 additions (migration 0016):** `distance_pc` (parsecs), `distance_method` (CHECK ∈ `{50mgc, curated, redshift}`, nullable; precedence is curated > 50 MGC > redshift), `common_name_augmented` and `surface_brightness_augmented` `{0,1}` provenance flags. **v0.42.0 (migration 0063):** nullable `source_key` stores stable upstream identity; a partial unique index on `(source_catalog_id, source_key)` applies when the key is non-NULL. **v0.44.0 (migration 0066):** the table is rebuilt with the same columns, indexes and `updated_at` trigger to add the object types `HH` (Herbig-Haro object), `ClG` (galaxy cluster) and `WR*` (Wolf-Rayet star). **v0.45.0 (migration 0067):** `common_name` holds only the preferred name (never a comma); the object's other names are in `dso_other_name`, and `common_name_augmented` is 1 exactly for objects on NightCrate's reviewed name list. |
| `dso_designation` | Many-to-one: many designations per DSO. 33-code closed CHECK vocabulary on `catalog` (ngc, ic, messier, caldwell, ugc, pgc, mcg, eso, arp, hickson, sharpless2, barnard, ldn, lbn, vdb, cederblad, pk, rcw, gum, mrk, terzan, pal, mel, cr, stock, ruprecht, abell, dolidze, dwb, hh, aco, png, wr). `UNIQUE(catalog, identifier)` — the same designation cannot point to two DSOs. Partial unique index enforces one `is_primary = 1` per DSO. Structured identifiers are stored in canonical form (`mcg` signed and padded `-02-05-050`, `png` `000.0+02.0`, `wr` lowercase suffix). `search_key` column (`designations.normalize_designation` of the display form: lowercase, whitespace/dash/underscore-stripped, long catalog names mapped to the short prefix, MCG and PN G signs kept) powers fast designation lookup. **v0.44.0 (migration 0066):** rebuilt with the same columns and indexes to add the catalogs `hh`, `aco`, `png` and `wr`. |
| `thumbnail_cache` (v0.16.0 migration 0017, extended by v0.17.0 migrations 0018 + 0019) | Target Planner LRU thumbnail cache metadata. Files live on disk under `APP_DIR/thumbnails/`. Rows carry `dso_id` FK (cascade-delete), `variant` (`list`/`detail`/`rig_framed`/`fov_simulator`/`checklist`), dimensions, nullable `fov_major_deg_x1000` / `fov_minor_deg_x1000` for rig-dependent variants, nullable `center_ra_deg_x1000` / `center_dec_deg_x1000` for panned `fov_simulator` tiles at arbitrary sky centres (NULL = pin to DSO native coords), a nullable `render_key` (v0.48.0, migration 0071: the `checklist` variant's render identity, NULL otherwise), absolute `file_path`, `source` (`dss2_color`/`dss2_red`/`dss2_blue`/`placeholder`), `bytes`, `fetched_at`, `last_access_at`, and a nullable `fetch_error` (non-null rows are backoff sentinels that expire after 10 minutes). Unique index spans `dso_id, variant, width, height, COALESCE(fov_major_deg_x1000, -1), COALESCE(fov_minor_deg_x1000, -1), COALESCE(center_ra_deg_x1000, -999999), COALESCE(center_dec_deg_x1000, -999999), COALESCE(render_key, '')` — distinct sentinels keep NULL separate from legitimate 0.0 RA. Index on `last_access_at` drives LRU eviction. Migration 0018 rebuilds the table (Pass A `detail` entries are wiped); 0019 ALTER-adds the centre columns + rebuilds the unique index — an app-startup orphan sweep deletes any now-stale on-disk JPEGs. **v0.18.0:** the `fov_simulator` variant is retired — the simulator now pulls from the DSO-agnostic `sky_tile_cache` table below. The `center_*_x1000` columns become vestigial for the simulator path (other variants default NULL). Runtime images are rendered from DSS2 colour HiPS tiles served by CDS or ESA ESASky. |

### v0.18.0 — Target Planner Pass C Sky-Tile Cache (1 table)

| Table | Purpose |
|-------|---------|
| `sky_tile_cache` (migration 0020) | DSO-agnostic tile cache for the FOV Simulator and DSO-catalog auto-zoom previews. Cells are keyed by `(hips_survey, healpix_nside, healpix_ipix, tier, cell_size_deg_x100, cell_width_px, cell_height_px, cell_i, cell_j)` — no FK to `dso`. NSIDE=8 partitions the sphere into 768 equal-area HEALPix regions; every cell in a region shares the region's tangent plane and tiles pixel-perfectly at shared edges. `tier` CHECK ∈ `{'narrow','med','wide'}` selects one of three resolution steps from the rig's major FOV. `source` CHECK ∈ `{'dss2_color','dss2_red','dss2_blue','placeholder'}`. Stores `file_path`, `bytes`, `fetched_at`, `last_access_at`, and a nullable `fetch_error` (same 10-minute backoff semantics as `thumbnail_cache`). Unique index spans the full key; additional indexes on `last_access_at` (LRU) and `(healpix_nside, healpix_ipix)` (region lookups). Two DSOs whose composites overlap inside a region share every cell in the overlap — the defining performance win over the DSO-keyed `thumbnail_cache`. Runtime cells are rendered from DSS2 colour HiPS tiles served by CDS or ESA ESASky. |

### v0.20.0 — DSO External References (1 table; v0.21.1 widens provider CHECK)

| Table | Purpose |
|-------|---------|
| `dso_external_ref` (migrations 0022 + 0023) | Associates Wikidata QIDs, Wikipedia article URLs, SIMBAD cross-references, and NED galaxy-DB links with canonical DSOs. Columns: `dso_id` (FK CASCADE), `provider` (CHECK ∈ `{'wikidata','wikipedia','simbad','ned'}` after migration 0023), nullable `language` (required for wikipedia, forbidden for the three language-agnostic providers — enforced in loader code), `identifier` (QID / article slug / SIMBAD ID / primary designation), `url`, `label`, optional `source_catalog_id`, `created_at`, `updated_at` (with trigger). `UNIQUE(dso_id, provider, language)` enforces one row per DSO per provider per language; a partial unique index `(dso_id, provider) WHERE language IS NULL` covers the language-agnostic case (SQLite treats NULLs as distinct in the main unique index). No global uniqueness on `(provider, language, identifier)` — a single resource may legitimately span multiple DSOs (Stephan's Quintet article = 5 galaxies; Crab Nebula Wikidata QID = NGC 1952 + Sh2-244). Populated by `catalog_loader/wikidata_loader.py` (bulk SPARQL fetch — Wikipedia + Wikidata + SIMBAD from P3083; NED synthesised from primary_designation gated by `GALAXY_TYPES`) and `catalog_loader/external_refs_loader.py` (editorial CSV overrides — precedence "later wins"). |

### v0.35.0 — Projects (2 tables)

| Table | Purpose |
|-------|---------|
| `project` (migrations 0029, 0031, 0073) | User-defined imaging project. `name` (NOT unique — migration 0031 allows duplicate project names), `description`, `notes`, `status` CHECK ∈ `{'active','ready_to_process','paused','complete','abandoned'}` (`ready_to_process` added by migration 0073), `active` soft-delete flag, timestamps with `updated_at` trigger, and the later `location_id` (0035) and `cover_sub_frame_id` (0037). Index on `active`. |
| `project_image` (migrations 0029, 0033) | File reference within a project. `project_id` FK CASCADE, `file_path` (supports `::` virtual paths for archives and pxiprojects), `display_order`, `is_main` with partial unique index enforcing at most one main per project, `notes`, timestamps with trigger. Index on `project_id`. (v0.37.0 / migration 0033 dropped the `staged` column — the project editor moved to save-as-you-go: edits persist immediately, no Save/Cancel.) |

### v0.36.0 — Project Thumbnails (1 table)

| Table | Purpose |
|-------|---------|
| `project_thumbnail` (migration 0032) | Per-project, per-size crop definitions for thumbnail generation. `project_id` FK CASCADE, `size` CHECK ('small', 'medium', 'large'), `source_image_id` FK to project_image (ON DELETE SET NULL), 4:3 frame as fractions of the source image (`crop_x`, `crop_y`, `crop_w`, `crop_h`); since v0.46.0 they may be negative or exceed 1, because a frame may extend onto a black mat within the image's 4:3 fit box. UNIQUE (project_id, size). Files at `{project_dir}/thumb_crop_{size}_{id}.jpg` (480×360, 800×600, 1200×900). Migration 0068 deleted every earlier row, because most were distorted. |

### v0.37.0 — Project Plate Solve + DSO Links (2 tables)

| Table | Purpose |
|-------|---------|
| `project_solve` (migrations 0034, 0065) | One plate solve per project (`project_id` FK CASCADE `UNIQUE`) of a **standalone** non-gallery image. Stores `image_path`, dimensions, the WCS solution, display fields, and solver provenance (`solver`, `star_catalog`, detected/matched counts, `rms_px`, `log_odds`, `solve_path`, `scale_stage`). Existing rows default to `solver='astap'`; native-only metrics are nullable. `rms_arcsec` is derived from `rms_px × pixel_scale_arcsec`. View-only; delete to re-solve. **Migration 0064** repairs saved standard-image row order; corrected rotation is `degrees(atan2(-CD1_2, CD2_2))`. |
| `project_dso` (migration 0034) | Catalog objects found in a solved frame. `solve_id` FK CASCADE, `dso_id` FK CASCADE, `is_main` (vestigial — v0.38.0 derives is_main from `project_target` instead; this column is no longer authoritative), `created_at`, `UNIQUE(solve_id, dso_id)`. **Every** in-FOV object is stored (not just mains) to power a future cross-project DSO search; one is auto-flagged main (nearest frame centre, tie-break largest). Deleting the solve cascades these rows. Indexes on `solve_id` and `dso_id`. |
| `project_rig` (migration 0035, v0.38.0) | Multi-rig project association. `project_id` FK CASCADE, `rig_id` FK, PRIMARY KEY (both). Indexes on each column. Supports dual-rig projects. |
| `project.location_id` (migration 0035, v0.38.0) | ALTER ADDed nullable `INTEGER REFERENCES location(id)` on `project`. No CASCADE: locations soft-delete; the row is preserved so references stay valid. |
| `project_session` (migration 0035, v0.38.0; `filter_label` added 0044, v0.41.1) | A capture batch (N identical light subs of one filter). `project_id` FK CASCADE, optional `rig_id`, **`filter_id` OR `line_name`** (CHECK enforced), `exposure_seconds > 0`, `gain` (nullable), `iso` (nullable, > 0; migration 0075), `num_subs > 0`, `binning` (nullable), `filter_label` (nullable — the header filter name a derived row was grouped on), `session_date` (nullable; date or ISO datetime), `notes`, `source` ('manual' \| 'auto'), timestamps with trigger. Rows are either hand-entered (`manual`) or rebuilt from the project's cataloged light frames by `services/session_derivation.py` (`auto`, one row per observing night × filter × exposure × gain × ISO × binning); derived rows are read-only over the API (409 on PATCH/DELETE). Integration in `api/project_sessions.py:_compute_integration` expands filter_id sessions through `filter_passband` (duo-band double-counts; spec §12). |
| `project_filter_goal` (migration 0035, v0.38.0) | **Dropped in v0.41.1 (migration 0045)** along with the per-filter goals feature. The integration bars are a totals read-out now, not a tracker. |
| `project_target` (migration 0036, v0.38.0) | **Persistent project↔dso link** — the single source of truth for "main targets". `project_id` FK CASCADE, `dso_id` FK CASCADE, UNIQUE per `(project_id, dso_id)`. Migration 0036 backfills from existing `project_dso.is_main = 1` rows. Creating a plate solve auto-inserts its best-guess main here; toggling the star on either the Overview or Plate Solve tab edits the same record. **`project_target` rows survive `DELETE /solve`** (cascade is on project, not solve). Indexes on each column. |

### v0.40.0 — Imaging Core (12 tables + 1 ALTER + 7 views, migration 0037)

| Table | Purpose |
|-------|---------|
| `ingestion_run` | One row per catalog/ingest pass. `project_id` FK CASCADE, `source_path`, `mode` CHECK (`catalog_in_place`/`copy_and_organize`/`reparse`), `status` CHECK (`running`/`completed`/`failed`/`cancelled`), running counters (`files_scanned`, `subs_inserted`, `subs_updated`, `subs_skipped`, `errors_count`), `errors_json`, `started_at`/`finished_at`. Provenance for every sub_frame / processed_image (§11). |
| `session` | **AUTO/ingest rig-night grouping** of sub frames (distinct from the MANUAL `project_session`). `project_id` FK CASCADE, `rig_id` FK, `start_utc` (NOT NULL)/`end_utc`, site fields (`site_name`, `latitude` CHECK ±90, `longitude` CHECK ±180, `elevation_m`, `bortle_class` CHECK 1–9), `conditions_notes`, timestamps with `updated_at` trigger. Indexes on project, rig, start (§5). |
| `processed_image` | Stacks / masters / finished images promoted to first-class. `project_id` FK NOT NULL CASCADE (each project owns its row — migration 0040), `UNIQUE(project_id, content_hash)`, `image_kind` CHECK (`master`/`stack`/`processed`/`other`), nullable `frame_type` + `line_name` (15-value vocab) + `filter_id`/`camera_id`/`telescope_id` FKs, `ncombine`, `total_exposure_seconds` (migration 0039 — integration time for masters), `date_obs_utc`, dimensions, `fits_header_json`, `ingestion_run_id` FK SET NULL, timestamps with trigger. |
| `sub_frame` | **The core atom** — lights, darks, flats, bias share this table via `frame_type` CHECK (`light`/`dark`/`flat`/`bias`/`dark_flat`/`unknown`). `project_id` FK NOT NULL CASCADE (each project owns its row — migration 0040); `UNIQUE(project_id, content_hash)` (SHA-256, idempotent re-ingest *per project*). Nullable grouping FKs: `session_id` (SET NULL), `rig_id`, `ingestion_run_id` (SET NULL). `accepted` 0/1 + `rejection_reason`/`rejection_source` CHECK. **Equipment is `rig_id` only** — inherited from the frame's source folder, which the *user* tagged (`project_source_folder.rig_id`); nothing is inferred from a header. Migration 0046 dropped camera/telescope/telescope_configuration/filter/mount/filter_wheel/focuser, and 0045 dropped the `rig_source`/`camera_source`/`filter_source` guards along with the per-frame override they protected. The classification source column `frame_type_source` CHECK (`auto`/`user`) (migration 0043; its target twin was removed in 0074) DOES remain — a hand-corrected frame type or target survives every re-scan. Capture settings (`exposure_seconds` CHECK ≥ 0 — bias may be ~0, gain, offset_adu, temps, binning, bit_depth, dimensions). `date_obs_utc` NOT NULL + `obs_mjd`; since v0.55.0 `date_obs_source` says where it came from (`header`, `exif_offset`, `maker_note`, `estimated_project_zone`, `estimated_computer_zone`, `file_time`). Pointing (ra/dec/rotation/pixel_scale/airmass). **Quality metrics** (`hfr`, `star_count`, `median_adu`, `background_adu`, `snr_estimate`) are filled by the v0.41.3 analyze pass (`services/frame_quality.py`): `hfr` is a median over detected stars **in pixels**, comparable only within a rig; since v0.55.0 the two `*_adu` columns are in the file's recorded units, named by `quality_units` (`adu` for integer data, `float` for floating-point data), and colour mosaics measure stars on merged per-colour blocks; `quality_method = 2` marks a v0.55.0 measurement (migration 0075 cleared earlier results except mono 16-bit FITS). Lights get all five; every other frame type gets the two `*_adu` only, so **a successfully analyzed dark still has `hfr` NULL** — which is why migration 0055 added `quality_analyzed_at` (NULL = never run) plus `quality_status` CHECK (`ok`/`no_stars`/`unreadable`) and `quality_error`, rather than keying "not analyzed" off `hfr`. Denormalized site. `object_hint` (raw OBJECT header) / `filter_name_hint` (the FILTER header, normalized to a display short-form — since v0.41.1 the ONLY filter fact a frame carries, driving the catalog filter pills and the session-derivation grouping) + `fits_header_json`. v0.55.0 (migration 0075) adds `iso` (raw frames; `gain` stays NULL), `camera_temp_c` (a camera-body reading), `filter_name_source` (`auto`/`user`, so a filter correction survives re-scans), `frame_type_basis` (which rule set the type), and `file_metadata_json` (raw-file metadata). Timestamps with trigger. **No light-needs-filter CHECK** — ingest must never fail on partial equipment. Many single + four partial composite calibration-match indexes (§6). |
| `file_location` | One row per cataloged file (any category), optionally linked to the sub_frame / processed_image it represents (multiple rows may share a sub_frame). `project_id` FK NOT NULL CASCADE (each project owns its row — migration 0040), `UNIQUE(project_id, path)`, `category` CHECK (`sub_frame`/`processed`/`pxiproject`/`log`/`other`), `sub_frame_id`/`processed_image_id` FKs CASCADE, `path_type` CHECK, `volume_label`, `size_bytes`, `file_hash`, `mtime`, `last_verified_at`/`last_verified_status` CHECK (`ok`/`missing`/`hash_mismatch`/`unreadable`) (§10). |
| `session_log_file` | **Empty in v0.40.0** (parsed v0.44.0). `session_id` FK CASCADE, `file_hash` UNIQUE, `path`, `source` CHECK (`nina`/`asiair`/`phd2`/`other`), covered start/end UTC, `parse_status` CHECK, `parse_error`, `raw_text` BLOB. |
| `session_event` | **Empty in v0.40.0** (v0.44.0). Session timeline event. `session_id` FK CASCADE, `event_utc`, `event_type` CHECK (22 values: session/slew/plate_solve/filter_change/exposure/autofocus/dither/meridian_flip/guiding/cooling/error/…), `event_data_json`, `related_sub_frame_id` FK SET NULL, `related_filter_id` FK. Index on (session, event_utc) + type. |
| `autofocus_run` | **Empty in v0.40.0** (v0.44.0). `session_id` FK CASCADE, `filter_id`/`focuser_id` FKs, triggered/completed UTC, `temperature_c`, initial/final position + hfr, `success` 0/1, `trigger_reason` CHECK, `source` CHECK, `raw_json` (§9). |
| `guiding_log_file` | **Empty in v0.40.0** (PHD2 parse v0.43.0). `session_id` FK CASCADE, `file_hash` UNIQUE, `path`, start/end UTC, `guide_camera_id`/`guide_scope_id`/`oag_id` FKs, `guide_pixel_scale_arcsec`, `parse_status` CHECK (§8). |
| `guiding_sample` | **Empty in v0.40.0** (v0.43.0). `guiding_log_file_id` FK CASCADE, `sample_utc`, RA/Dec error + correction (arcsec), `snr`, `star_mass`, `frame_number`. Index on (log_file, sample_utc) for per-sub time-range RMS lookups (§8/§14). |
| `dither_event` | **Empty in v0.40.0** (v0.43.0). `guiding_log_file_id` FK CASCADE, `dither_utc`, RA/Dec offset arcsec, `settle_completed_utc`, `settle_failed` 0/1. |
| `project_source_folder` | Project ↔ source-folder binding. `project_id` FK CASCADE, `path`, `is_primary` 0/1 with partial unique index enforcing at most one primary per project, `UNIQUE(project_id, path)`, `added_at`. |
| `project.cover_sub_frame_id` | ALTER ADDed nullable `INTEGER REFERENCES sub_frame(id)` on `project` — deferred back-reference resolved now that `sub_frame` exists. |

### v0.40.0 — Imaging Core Views (7)

| View | Purpose |
|------|---------|
| `matching_darks` | `(light_id, dark_id)` pairs in the same project: dark matches light on rig + camera + gain + ISO + exposure + binning, with set_temp within ±1.0 °C, except for raw lights (`file_metadata_json` set), whose uncooled cameras skip the temperature rule (never on filter). Both sides `accepted = 1`. |
| `matching_flats` | `(light_id, flat_id)` pairs: flat matches on rig + camera + gain + ISO + filter + binning + telescope_configuration (optical-train state matters). Both sides accepted. |
| `matching_bias` | `(light_id, bias_id)` pairs: bias matches on rig + camera + gain + ISO + binning. Both sides accepted. |
| `calibration_coverage` | Per accepted light: `has_dark`/`has_flat`/`has_bias` (1/0) via EXISTS over the three match views. |
| `session_summary` | Per-session rollup: duration_hours, total_subs, accepted/rejected lights, accepted_light_minutes, distinct targets/filters. |

### v0.41.0 — Attribution Source (3 ALTERs, migration 0041) — **removed in v0.41.1**

`sub_frame.rig_source` / `camera_source` / `filter_source` guarded a per-frame equipment
override against the automated re-resolution pass. Migration 0045 dropped all three when
automatic equipment identification was removed.

### v0.41.1 — Classification Source (2 ALTERs, migration 0043)

| Column | Purpose |
|--------|---------|
| `sub_frame.frame_type_source` | `TEXT NOT NULL DEFAULT 'auto'` CHECK (`auto`/`user`). `user` marks a hand-corrected frame type; `_reclassify_dark_flats` and the re-scan UPDATE both skip it. Needed because the dark → dark_flat promotion is heuristic (±20 % exposure match) and re-runs on every scan. |
| `sub_frame.project_target_source` | Same contract for `project_target_id`. **Removed in migration 0074 (v0.54.1)**, with the per-frame target itself. |

### v0.41.1 — Session Derivation + Equipment-Resolution Removal (migrations 0044–0046)

| Migration | Change |
|-----------|--------|
| `0044.session_derivation` | ALTER-adds `project_session.filter_label`. Clears `session.rig_id` and every equipment FK on `sub_frame` / `processed_image` — nothing writes them any more, so the partly-populated values (including a handful of manual overrides) are cleared rather than left as half-truths. |
| `0045.drop_equipment_resolution` | Drops `project_filter_goal` + `project_filter_goal_progress` (goals feature), the three alias tables + `unresolved_equipment_observation` (alias review queue), and `sub_frame.rig_source` / `camera_source` / `filter_source`. |
| `0046.header_keyed_calibration` | Rebuilds `matching_darks` / `matching_flats` / `matching_bias` / `calibration_coverage` on header facts (exposure, gain, binning, set-temp ±1 °C, `filter_name_hint`) scoped to project **and rig**; drops `integration_time_per_project_filter`; drops the remaining equipment FKs on `sub_frame` / `processed_image` (keeping `rig_id`); adds `project_source_folder.rig_id`. Views must be dropped before the columns they name. |

**Why 0046 was needed:** the original views compared `d.camera_id = l.camera_id` with a plain
`=`. Once 0044 cleared every `camera_id`, that comparison is `NULL` rather than TRUE, so the
join failed before it ever reached the exposure test and every view silently returned zero
rows. Nullable terms in a match view must use `IS`.

### v0.42.0 — Catalog Identity + Saved-Solve Row Order (migrations 0063–0064)

| Migration | Change |
|-----------|--------|
| `0063.dso_source_key` | Adds `dso.source_key`, its partial unique source/key index, and `dso_catalog_source.keys_assigned` for stable catalog identity and the one-time legacy reconciliation pass. |
| `0064.project_solve_row_order` | Python migration that flips `crpix2`, `cd1_2`, and `cd2_2` and recomputes rotation for saved on-disk PNG/JPEG/TIFF project solves. It excludes paths containing `::` and all other formats. |

### v0.43.0 — Native Plate Solver (migration 0065)

| Migration | Change |
|-----------|--------|
| `0065.project_solve_solver` | Adds solver provenance and nullable built-in-solver quality fields to `project_solve`; existing rows are marked `astap`. |

### v0.44.0 — Optional Catalogs, Groups and Source Entries (migration 0066)

| Migration | Change |
|-----------|--------|
| `0066.more_catalogs` | Rebuilds `dso` and `dso_designation` under `PRAGMA legacy_alter_table = ON` (with foreign keys off), copying every row with its id and recreating their indexes and the `dso` trigger, to widen the closed CHECK vocabularies: catalogs `hh`, `aco`, `png`, `wr`; object types `HH`, `ClG`, `WR*`. Creates the four tables below. |

| Table | Purpose |
|-------|---------|
| `dso_group` | A catalog entry that covers several objects ("part of"), such as Arp 244 or LBN 191 (the Cygnus Loop). `catalog` (same CHECK vocabulary as `dso_designation.catalog`), `identifier`, `display_form`, `search_key`, `UNIQUE(catalog, identifier)`. Nullable `whole_dso_id` FK → `dso` CASCADE points at the entry's own object when it has one (LBN 191); NULL when the entry is only a view of its members (Arp 244). Index on `search_key`. Nullable `common_name` (migration 0067) names a group with no object of its own (Arp 244, the Antennae Galaxies), from NightCrate's reviewed list. Catalog-derived: rebuilt in each catalog object step. |
| `dso_other_name` | An object's names after its preferred `dso.common_name`, in display order (migration 0067). `dso_id` FK → `dso` CASCADE, `name` (non-empty, no comma), `position` ≥ 1; `UNIQUE(dso_id, name COLLATE NOCASE)` and `UNIQUE(dso_id, position)`. Catalog-derived (`user_links.CATALOG_DERIVED_TABLES`): it never keeps an object alive the way a user link does. Rewritten for the objects each object step writes; an inactive object kept for a user link keeps its rows. |
| `dso_group_member` | Members of a `dso_group`. `group_id` FK CASCADE, `dso_id` FK → `dso` CASCADE, PRIMARY KEY `(group_id, dso_id)`. Index on `dso_id`. Catalog-derived. |
| `dso_source_entry` | Provenance: one row per contributing catalog entry. `source_catalog_id` FK → `dso_catalog_source`, `source_key`, `catalog_id` (the logical optional catalog, e.g. `png`, `abell_pn`, `barnard`, or `openngc`), `dso_id` FK → `dso` CASCADE; PRIMARY KEY `(source_catalog_id, source_key, catalog_id)`, so one HASH row can belong to both `png` and `abell_pn`. A merged entry points at the object it merged into. Index on `dso_id`. Catalog-derived; catalog removal reads it as evidence and identity matching follows it through remove and re-add. |
| `dso_catalog_applied` | Per-database record of what each optional catalog's last object step applied. `catalog_id` TEXT PRIMARY KEY, `state` CHECK ∈ `{'on','removed'}` (no row means off), `applied_at` default `datetime('now')`. The app-wide choice lives outside the database in `catalogs/choice.json`; this table keeps a lost or corrupt choice file from removing or re-enabling anything. No FK to `dso`. |

### v0.46.0 — Thumbnail framings cleared (migration 0068)

| Migration | Change |
|-----------|--------|
| `0068.clear_thumbnail_crops` | `DELETE FROM project_thumbnail`. Earlier framings couldn't be trusted under the new 4:3 contract: the old editor kept each shape in image proportions, not pixels, so most were distorted, and small and medium were square. The table and its AUTOINCREMENT sequence are kept, so new crop ids never repeat old ones. No schema change. Leftover `thumb_crop_*` files are no longer served, and the project's next successful thumbnail save deletes them. |

### v0.47.0 — Rig history, project setups, project software (migration 0069)

Rules: [development decisions](docs/development-decisions.md#rig-history-and-project-setups).

| Table / View | Purpose |
|--------------|---------|
| `rig_setup` | An earlier setup of a rig, saved by a "from now on" equipment change: `rig_id` FK CASCADE, `until_at`, and the rig's part columns (`telescope_configuration_id` and `camera_id` NOT NULL; wheel, single filter, mount, focuser, OAG, guide scope, guide camera, computer nullable). `UNIQUE (id, rig_id)` backs the stamp table's composite FK. Index on `rig_id`. |
| `rig_setup_filter_slot`, `rig_setup_software` | The earlier setup's slots (`PRIMARY KEY (rig_setup_id, slot_number)`, `UNIQUE (rig_setup_id, filter_id)`) and software, both CASCADE from `rig_setup`. |
| `sub_frame_rig_setup` | Stamps: `(sub_frame_id, rig_id)` PRIMARY KEY, `sub_frame_id` FK CASCADE, FK `(rig_setup_id, rig_id)` → `rig_setup (id, rig_id)` CASCADE, so a stamp can't name another rig's setup. One row per frame and rig. Index on `rig_setup_id`. |
| `project_session.rig_setup_id` | `ALTER TABLE ADD COLUMN`, FK → `rig_setup` ON DELETE SET NULL, indexed. A batch's setup; NULL means the rig's current setup. |
| `project_rig_change` | A project's own changes to one rig, PRIMARY KEY `(project_id, rig_id)`, `project_id` FK CASCADE. `telescope_configuration_id` and `camera_id` count as changed when not NULL; the other groups have `*_changed` flags (0/1) beside their columns: `filters_changed` (`filter_wheel_id`, `single_filter_id`), `mount_changed`, `focuser_changed`, `guider_changed` (`oag_id`, `guide_scope_id`), `guide_camera_changed`, `computer_changed`, `software_changed`. `updated_at` trigger. |
| `project_rig_change_filter_slot`, `project_rig_change_software` | The changed slots and software, FK `(project_id, rig_id)` → `project_rig_change` CASCADE; used only while the matching flag is set. |
| `software_version`, `project_software` | See section 11. |
| `sub_frame_equipment` (view) | Each frame's effective `telescope_configuration_id` and `camera_id`: the project's change, else the frame's stamp for its current rig, else the rig. The frame list's pixel scale, full-scale ADU and arcsec sorts read it. |
| `matching_darks`, `matching_flats`, `matching_bias`, `calibration_coverage` (views) | Recreated: darks and bias also compare the effective camera, flats the effective camera and telescope configuration. |

### v0.47.0 — Night notes (migration 0070)

| Table | Purpose |
|-------|---------|
| `project_night_note` | One note per project and observing night: `project_id` FK CASCADE, `night_date` (civil `YYYY-MM-DD`, GLOB CHECK), `notes` (CHECK non-blank after trim), `created_at`, `updated_at`; PRIMARY KEY `(project_id, night_date)`. Separate from `project_session`, so rebuilding derived batches never removes a note. |

### v0.48.0 — Messier checklist survey images (migration 0071)

Rules: [development decisions](docs/development-decisions.md#messier-checklist).

| Migration | Change |
|-----------|--------|
| `0071.thumbnail_checklist` | Rebuilds `thumbnail_cache` (rename, create, copy every row with its id, drop, recreate its three indexes) to widen the `variant` CHECK with `checklist` and add the nullable `render_key`. The unique index adds `COALESCE(render_key, '')`. A `checklist` row's key is `r{revision}_ra{RA×10⁴}_dec{Dec×10⁴}_f{field in millidegrees}_800x600` (revision 1); existing rows keep NULL. No foreign key points at the table. |

### v0.50.0 — Files a scan couldn't catalog (migration 0072)

Rules: [development decisions](docs/development-decisions.md#projects-catalog-and-sessions).

| Migration | Change |
|-----------|--------|
| `0072.uncataloged_file` | Creates `uncataloged_file`: one row per (project, path) that a scan could list but could not catalog. It has `reason` CHECK (`damaged`/`unsupported`/`unreadable`), `message`, `run_id` FK SET NULL, and `detected_at` (ISO UTC). The project FK cascades. A new table only: no existing row changes. |

| Table | Purpose |
|-------|---------|
| `uncataloged_file` | One row per project path that the latest covering scan could list but could not catalog. `reason` is `damaged`, `unsupported`, or `unreadable`; `(project_id, path)` is unique. The project FK cascades and the detecting ingestion run FK sets null. |

### v0.53.0 — The Ready to process status (migration 0073)

Rules: [development decisions](docs/development-decisions.md#the-home-page).

| Migration | Change |
|-----------|--------|
| `0073.project_ready_to_process` | Rebuilds `project` to widen its `status` CHECK to `active`, `ready_to_process`, `paused`, `complete`, `abandoned`. `project` is a parent table, so the rebuild runs under `PRAGMA legacy_alter_table = ON` (as 0040 does), keeping all 16 child foreign keys pointing at `project`. All ten columns are kept, `location_id` and `cover_sub_frame_id` included, and `idx_project_active` and `trg_project_updated_at` are recreated. The `sqlite_sequence` counter is carried over separately, because a plain copy would lower it after the highest project had been deleted. No row changes. |

### v0.54.1 — The per-folder target removed (migration 0074)

| Migration | Change |
|-----------|--------|
| `0074.drop_folder_and_frame_target` | Drops `project_source_folder.project_target_id`, `sub_frame.project_target_id` and `sub_frame.project_target_source`, their indexes (`idx_source_folder_target`, `idx_sub_frame_target`), and `session_summary.distinct_targets`. Nothing read them beyond the frames table's Target column and the frame corrections, both removed (Fred, 2026-11-15). Both tables are rebuilt under `PRAGMA legacy_alter_table = ON`, as 0073 does, so `sub_frame`'s children (`file_location`, `session_event`, `sub_frame_rig_setup`, `project`) keep pointing at `sub_frame`. The legacy tables are dropped before the indexes and the `updated_at` trigger are recreated, both `sqlite_sequence` counters are carried over, and every other column, constraint and row is unchanged. The project's own targets (`project_target`) are untouched. |

### v0.55.0 — Colour subs and camera raw files (migrations 0075–0076)

Rules: [development decisions](docs/development-decisions.md#colour-subs-and-camera-raw-files).

| Migration | Change |
|-----------|--------|
| `0075.colour_and_raw_frames` | Adds columns to `sub_frame`: `iso` (raw frames; `gain` stays NULL), `camera_temp_c` (a camera-body reading, never the sensor's), `filter_name_source` (`auto`/`user`, so a filter correction survives rescans), `date_obs_source` (`header`, `exif_offset`, `maker_note`, `estimated_project_zone`, `estimated_computer_zone`, `file_time`), `frame_type_basis` (`header`, `sky`, `file_name`, `folder_name`), `file_metadata_json`, `quality_method` and `quality_units` (`adu`/`float`). Adds `project_session.iso`. Clears earlier quality results (`hfr`, `star_count`, `median_adu`, `background_adu`, `snr_estimate`, `quality_*`) except mono 16-bit FITS without scaling or a colour pattern, whose numbers are unchanged; those are tagged `adu`. Every XISF result is cleared, because nothing stored proves its format. Rejection fields are kept. Recreates `matching_darks`, `matching_flats` and `matching_bias` with ISO matching; raw darks skip the ±1 °C set-point rule. `calibration_coverage` is recreated unchanged. Adding columns needs no table rebuild. |
| `0076.legacy_date_obs_source` | Sets `sub_frame.date_obs_source = 'file_time'` on frames cataloged before v0.55.0 (`file_metadata_json` NULL, source still `header`) whose stored header has no non-blank `DATE-OBS` or `DATE-UTC`, or no valid header JSON. Before v0.55.0 such frames took the file's modification time, and 0075's default would otherwise call it a header time. Affected rows also get the migration time in `updated_at` (the update trigger); no other column changes. |

### v0.56.0 — Which file a saved star analysis came from (migrations 0077–0078)

| Migration | Change |
|-----------|--------|
| `0077.aberration_source` | Adds nullable `source_size` (bytes) and `source_mtime_ns` to `aberration_analysis`, so a replaced file is measured again. NULL marks an older row, which is measured again once its file can be read and served as it is while the file is offline. |
| `0078.aberration_project_identity` | Adds nullable `project_identity` (JSON) to `aberration_analysis`: a PixInsight project's manifest, image index and backing file. NULL for other files and older rows. |
