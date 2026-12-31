# NightCrate

NightCrate is a free, open-source app for astrophotographers. Plan a night,
catalog your exposures in place and review what you captured on your computer.
Use your usual processing software to reject frames, stack and process images.

![Target planner showing tonight's imaging options](docs/screenshots/planner-tonight.png)

- Compare targets by visibility, moonlight and how they fit your camera.
- Check the weather against your own imaging rules at each site.
- Track exposure time by night, filter and equipment setup.
- Browse your gallery and see your progress through the Messier list.
- Inspect image statistics and star shapes, and identify objects by plate solving.
- Review PHD2 guiding logs and compare selected stretches of a run.
- Keep earlier equipment setups with the projects that used them.

## Install

Download the [latest release](https://github.com/fbaptiste/nightcrate/releases/latest)
and choose the file for your computer.

- **Mac** with Apple silicon and macOS 14 or later. Open the `.dmg` and drag
  NightCrate into **Applications**.
- **Windows** on 64-bit Intel or AMD. Run the `-setup.exe` installer.
- **Linux** on 64-bit Intel or AMD. Make the `.AppImage` executable and run it.
  Camera raw files are disabled in the Linux app.

NightCrate doesn't include an object catalog. After setup, download OpenNGC in
**Admin** → **Catalogs**, or the planner stays empty.

For first-launch warnings, follow the [installation guide](https://github.com/fbaptiste/nightcrate/wiki/Install).
The [wiki](https://github.com/fbaptiste/nightcrate/wiki) covers first steps,
planning, catalogs, backups and using NightCrate on other devices.

## Run from source

Install Python 3.14, [uv](https://docs.astral.sh/uv/), Node.js 22.12 or later
with npm, and Make. From the repository root, run `make install` once. Use
`make dev` for development or `make start` for the built app.

```sh
make install

make dev      # Development servers, frontend on port 5173 and backend on 8000
make start    # Build the frontend and serve the app on port 8765
```

On Intel Macs, source builds are untested. Install Xcode Command Line Tools
(`xcode-select --install`), a Rust toolchain and OpenSSL. The locked version
of `cryptography` needs a source build there.

Camera raw support requires both `rawpy` and `exiv2`. Intel Macs lack a
`rawpy` build. On Mac, `exiv2` requires macOS 14 or later. Linux source builds
can use both libraries. If either is unavailable, raw support is disabled.
Colour FITS and XISF still work.

The built-in plate solver uses a separate star download. Alternatively, install
[ASTAP](https://www.hnsky.org/astap.htm) and its star database.

## Access and security

NightCrate trusts the local user. Its file browser can access files the app
has permission to read. The installed app and `make start` allow other devices
only after you enable access and pair each device. Forecasts, sky surveys,
catalog downloads and update checks contact external services.

Use `make dev-lan` only on a trusted private network. It exposes both
development servers without pairing or authentication and allows cross-origin
requests to the backend. Keep certificates and databases out of version control.

## Contributing

See the [documentation index](docs/README.md) and [project guidance](CLAUDE.md).
Run `make test` for backend tests and `npm run build` in `frontend/` to check
the frontend. Report problems in [GitHub Issues](https://github.com/fbaptiste/nightcrate/issues).

## License

Copyright (C) 2026 Fred Baptiste.

NightCrate is free software: you can redistribute it and/or modify it under the
terms of the [GNU General Public License](LICENSE) as published by the Free
Software Foundation, either version 3 of the License, or (at your option) any
later version. It is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or
FITNESS FOR A PARTICULAR PURPOSE. See the license for details.

Earlier releases keep the licence they were released under: v0.3.0a–v0.10.1
GPL-3.0, v0.12.0–v0.41.10 MIT. NightCrate's own catalog data in
`backend/src/nightcrate/data/catalogs/nightcrate/` has the same licence as the
code from v0.45.0; through v0.44.0 it was MIT.
Dependency and data-source acknowledgments follow.

## Open Source Acknowledgments

Libraries and data sources used by NightCrate:

### Backend (Python)

| Library | License | Copyright |
|---|---|---|
| [NumPy](https://numpy.org/) | BSD 3-Clause | Copyright (c) 2005-2025, NumPy Developers |
| [SciPy](https://scipy.org/) | BSD 3-Clause | Copyright (c) 2001-2025, SciPy Developers |
| [Astropy](https://www.astropy.org/) | BSD 3-Clause | Copyright (c) 2011-2025, Astropy Developers |
| [Pillow](https://python-pillow.org/) | MIT-CMU (PIL License) | Copyright (c) 1997-2011 by Secret Labs AB; Copyright (c) 1995-2011 by Fredrik Lundh; Copyright (c) 2010-2025 by Jeffrey A. Clark and contributors |
| [FastAPI](https://fastapi.tiangolo.com/) | MIT | Copyright (c) 2018 Sebastián Ramírez |
| [Uvicorn](https://www.uvicorn.org/) | BSD 3-Clause | Copyright (c) 2017-present, Encode OSS Ltd |
| [Pydantic](https://docs.pydantic.dev/) | MIT | Copyright (c) 2017-2025, Samuel Colvin and Pydantic Contributors |
| [httpx](https://www.python-httpx.org/) | BSD 3-Clause | Copyright (c) 2019, Encode OSS Ltd |
| [aiosqlite](https://github.com/omnilib/aiosqlite) | MIT | Copyright (c) Amethyst Reese |
| [yoyo-migrations](https://ollycope.com/software/yoyo/) | Apache 2.0 | Copyright (c) Oliver Mayfield-Sherborne |
| [aiofiles](https://github.com/Tinche/aiofiles) | Apache 2.0 | Copyright (c) Tin Tvrtković |
| [python-multipart](https://github.com/Kludex/python-multipart) | Apache 2.0 | Copyright (c) 2012-2013 Andrew Dunham |
| [platformdirs](https://github.com/tox-dev/platformdirs) | MIT | Copyright (c) platformdirs contributors |
| [lz4](https://github.com/python-lz4/python-lz4) | BSD 3-Clause | Copyright (c) 2012-2023, Jonathan Underwood |
| [zstandard](https://github.com/indygreg/python-zstandard) | BSD 3-Clause | Copyright (c) 2016-present, Gregory Szorc |
| [defusedxml](https://github.com/tiran/defusedxml) | PSF-2.0 | Copyright (c) 2013-2023, Christian Heimes |
| [tifffile](https://github.com/cgohlke/tifffile) | BSD 3-Clause | Copyright (c) 2008-2026, Christoph Gohlke |
| [imagecodecs](https://github.com/cgohlke/imagecodecs) | BSD 3-Clause | Copyright (c) 2008-2026, Christoph Gohlke |
| [bottleneck](https://github.com/pydata/bottleneck) | BSD 2-Clause | Copyright (c) 2010-2019, Keith Goodman |
| [sep](https://github.com/kbarbary/sep) | LGPL-3.0-or-later | Copyright (c) 2014, Kyle Barbary |
| [py7zr](https://github.com/miurahr/py7zr) | LGPL-2.1+ | Copyright (c) 2019-2025, Hiroshi Miura |
| [rawpy](https://github.com/letmaik/rawpy) | MIT | Copyright (c) 2014 Maik Riechert |
| [LibRaw](https://www.libraw.org/) (bundled with rawpy, without the GPL demosaic packs) | LGPL-2.1 (chosen of LGPL-2.1 or CDDL-1.0) | Copyright (C) 2008-2024 LibRaw LLC |
| [python-exiv2](https://github.com/jim-easterbrook/python-exiv2) | GPL-3.0-or-later | Copyright (C) 2021-2026 Jim Easterbrook |
| [Exiv2](https://exiv2.org/) (bundled with python-exiv2) | GPL-2.0-or-later | Copyright (C) 2004-2024 Exiv2 authors |
| [JasPer](https://jasper-software.github.io/jasper/), [libjpeg-turbo](https://libjpeg-turbo.org/), [Little CMS](https://www.littlecms.com/) (bundled with rawpy) | JasPer-2.0; BSD-3-Clause, IJG and Zlib; MIT | Their authors; the installed app's notices carry each full licence |
| [inih and INIReader](https://github.com/benhoyt/inih), [Brotli](https://github.com/google/brotli), [GNU libintl](https://www.gnu.org/software/gettext/) (bundled with python-exiv2) | BSD-3-Clause; MIT; LGPL-2.1-or-later | Their authors; the installed app's notices carry each full licence |
| [libcurl 8.10.1](https://curl.se/) with [OpenSSL 3.3.2](https://www.openssl.org/) inside it (bundled with python-exiv2 on Windows) | curl; Apache 2.0 | Copyright (c) 1996-2024 Daniel Stenberg and many contributors; The OpenSSL Project Authors |
| [mlx](https://github.com/ml-explore/mlx) | MIT | Copyright (c) 2023-2026, Apple Inc. |
| [timezonefinder](https://github.com/jannikmi/timezonefinder) | MIT | Copyright (c) 2016-2026, Jannik Michelfeit |
| [tzdata](https://github.com/python/tzdata) | Apache 2.0 (IANA time zone data: public domain) | Copyright (c) 2020, Paul Ganssle (Google); Copyright (c) 2026, Stan Ulbrych |
| [astropy-healpix](https://github.com/astropy/astropy-healpix) | BSD 3-Clause | Copyright (c) Astropy Developers |
| [cryptography](https://cryptography.io/) | BSD 3-Clause (chosen from Apache 2.0 OR BSD 3-Clause) | Copyright (c) Individual contributors. |
| [OpenSSL 4.0.3](https://www.openssl.org/) (bundled inside cryptography) | Apache 2.0 | Copyright (c) 1998-2026 The OpenSSL Project Authors. cryptography's compiled part includes OpenSSL and a set of Rust libraries, listed with their licences in the installers' licence notices. |
| [segno](https://segno.readthedocs.io/) | BSD 3-Clause | Copyright (c) 2016 - 2025, Lars Heuer |
| [psutil](https://github.com/giampaolo/psutil) | BSD 3-Clause | Copyright (c) 2009, Jay Loden, Dave Daeschler, Giampaolo Rodola |

### Frontend (TypeScript / React)

| Library | License | Copyright |
|---|---|---|
| [React](https://react.dev/) | MIT | Copyright (c) Meta Platforms, Inc. and affiliates |
| [MUI](https://mui.com/) (Material UI + X Community) | MIT | Copyright (c) MUI |
| [Emotion](https://emotion.sh/) (@emotion/react, @emotion/styled) | MIT | Copyright (c) Emotion team and other contributors |
| [D3.js](https://d3js.org/) | ISC | Copyright (c) 2010-2025, Michael Bostock |
| [Zustand](https://github.com/pmndrs/zustand) | MIT | Copyright (c) 2019 Paul Henschel |
| [TanStack Query](https://tanstack.com/query) | MIT | Copyright (c) 2021-present Tanner Linsley |
| [React Router](https://reactrouter.com/) | MIT | Copyright (c) React Training LLC 2015-2019; Copyright (c) Remix Software Inc. 2020-2021; Copyright (c) Shopify Inc. 2022-2023 |
| [dnd kit](https://dndkit.com/) (@dnd-kit/core, @dnd-kit/sortable, @dnd-kit/utilities) | MIT | Copyright (c) 2021, Claudéric Demers |
| [KaTeX](https://katex.org/) | MIT | Copyright (c) 2013-2020 Khan Academy and other contributors |
| [react-markdown](https://github.com/remarkjs/react-markdown) | MIT | Copyright (c) Espen Hovlandsdal |
| [remark-gfm](https://github.com/remarkjs/remark-gfm) | MIT | Copyright (c) Titus Wormer |
| [Vite](https://vite.dev/) | MIT | Copyright (c) 2019-present, VoidZero Inc. and Vite contributors |
| [Geist Font](https://vercel.com/font) | SIL OFL 1.1 | Copyright (c) 2023 Vercel |

### Desktop app

The installers' window, updater and packaging. Each installer also carries
the full licence notices for every component it ships.

| Component | License | Copyright |
|---|---|---|
| [Tauri](https://tauri.app/) | MIT or Apache 2.0 | Copyright (c) 2017 - Present Tauri Apps Contributors |
| Tauri plugins: single-instance, window-state, updater | MIT or Apache 2.0 | Copyright (c) 2017 - Present Tauri Apps Contributors; The Tauri Programme in the Commons Conservancy |
| [rfd](https://github.com/PolyMeilex/rfd) (the Save dialog) | MIT | Copyright (c) 2022 Bartłomiej Maryńczak |
| [objc2, objc2-foundation, objc2-core-location](https://github.com/madsmtm/objc2) (location in the Mac app) | MIT; objc2-core-location: MIT, Apache 2.0 or Zlib | Copyright Mads Marquart |
| [cx_Freeze](https://cx-freeze.readthedocs.io/) | PSF-2.0 | Copyright © 2020-2026, Marcelo Duarte; © 2007-2019, Anthony Tuininga; © 2001-2006, Computronix (Canada) Ltd. |

### External Programs

Invoked across a process boundary; their licenses do not propagate to NightCrate.

| Program | License | Notes |
|---|---|---|
| [ASTAP](https://www.hnsky.org/astap.htm) | MPL-2.0 (main program; some files LGPL-3.0+ or GPL-2.0+) | Optional alternative plate solver, invoked via subprocess. Not bundled. |

### Data Sources

| Dataset | License | Attribution |
|---|---|---|
| [Siril Astrometry Catalogue extracted from Gaia DR3](https://doi.org/10.5281/zenodo.14692304) | CC BY 4.0 | Prepared by the Siril team. Downloaded at runtime from Zenodo into the user's app-data folder and not bundled. The Gaia data is also under ESA's CC BY-NC 3.0 IGO terms; NightCrate makes no claim that it may be used commercially. |
| [ESA Gaia DR3](https://www.cosmos.esa.int/gaia) | CC BY-NC 3.0 IGO | This work has made use of data from the European Space Agency (ESA) mission Gaia (https://www.cosmos.esa.int/gaia), processed by the Gaia Data Processing and Analysis Consortium (DPAC, https://www.cosmos.esa.int/web/gaia/dpac/consortium). Funding for the DPAC has been provided by national institutions, in particular the institutions participating in the Gaia Multilateral Agreement. |
| [OpenNGC](https://github.com/mattiaverga/OpenNGC) | CC-BY-SA-4.0 | Verga, Mattia. OpenNGC — Database of NGC and IC objects. Fetched at runtime from GitHub into the user's app-data folder (`APP_DIR/catalogs/openngc/`); no catalog data is bundled with the repo. OpenNGC aggregates data from NED, SIMBAD, HyperLEDA, and other public astronomical databases. |
| [VizieR](https://vizier.cds.unistra.fr) | CDS public | This research has made use of the VizieR catalogue access tool, CDS, Strasbourg, France (DOI: 10.26093/cds/vizier). The catalogs below that name a VizieR table are optional. Each is downloaded at runtime at the user's request, from CDS Strasbourg or one of its mirrors (Harvard and IDIA South Africa over HTTPS; Tokyo, Beijing and India over plain HTTP as a fallback), into the user's app-data folder (`APP_DIR/catalogs/vizier/`); none is bundled. |
| Sharpless 2 (VizieR VII/20) | CDS public | Sharpless, S. 1959, ApJS 4, 257. HII regions. |
| Barnard (VizieR VII/220A) | CDS public | Barnard, E. E. 1927, *Barnard's Catalogue of 349 Dark Objects in the Sky*. |
| LBN (VizieR VII/9) | CDS public | Lynds, B.T. 1965 — Catalogue of Bright Nebulae, Astrophysical Journal Supplement Series 12, 163 (VizieR VII/9). |
| LDN (VizieR VII/7A) | CDS public | Lynds, B.T. 1962 — Catalogue of Dark Nebulae, Astrophysical Journal Supplement Series 7, 1 (VizieR VII/7A). |
| ACO (VizieR VII/110A) | CDS public | Abell, G.O., Corwin, H.G. Jr. & Olowin, R.P. 1989 — A Catalogue of Rich Clusters of Galaxies, Astrophysical Journal Supplement Series 70, 1 (VizieR VII/110A). |
| MCG (VizieR VII/62A, VII/100) | CDS public | Vorontsov-Velyaminov, B.A., Krasnogorskaya, A.A. & Arkhipova, V.P. 1962–1974 — Morphological Catalogue of Galaxies, volumes 1–5 (VizieR VII/62A, VII/100). |
| Arp (VizieR VII/192) | CDS public | Arp, H. 1966 — Atlas of Peculiar Galaxies; Webb, D. 1996 — Arp's Peculiar Galaxies index (VizieR VII/192). |
| Herbig-Haro objects (VizieR V/104) | CDS public | Reipurth, B.: 1999, A general catalogue of Herbig-Haro objects, 2. edition, http://casa.colorado.edu/hhcat (VizieR V/104). |
| Wolf-Rayet stars (VizieR III/215) | CDS public | van der Hucht, K.A. 2001 — The Seventh Catalogue of Galactic Wolf-Rayet stars, New Astronomy Reviews 45, 135 (VizieR III/215). |
| HASH PN database (VizieR V/163) | CDS public; HASH asks for this citation and acknowledgement | Parker, Q.A., Bojičić, I.S. & Frew, D.J. 2016 — HASH: the Hong Kong/AAO/Strasbourg Hα planetary nebula database, Journal of Physics: Conference Series 728, 032008. This research has made use of the HASH PN database at hashpn.space (VizieR V/163). One download serves both the planetary nebula and the Abell planetary nebula catalogs. The Abell catalog covers 85 of the 86 Abell numbers; Abell 85 (CTB 1) is a supernova remnant. |
| Melotte | GPL-3.0-or-later (NightCrate's own list) | Melotte 1915, MmRAS 60, 175 (A Catalogue of Star Clusters shown on Franklin-Adams Chart Plates), transcribed and checked by NightCrate. Positions and sizes of clusters without an NGC or IC number: Hunt & Reffert 2023, A&A 673, A114, or SIMBAD. Ships with the app (`melotte.csv`). |
| NightCrate editorial data | GPL-3.0-or-later | NightCrate's own reviewed lists ship with the app in `backend/src/nightcrate/data/catalogs/nightcrate/`: common names (each checked against two independent sources, among them SIMBAD, NED, Wikidata or Wikipedia, and NASA, ESA, ESO, NOIRLab and RASC publications), distances and surface brightness, Sharpless cross-references, external-reference overrides, the Melotte list, reviewed Arp members, the "part of" list and match overrides. |
| Star cluster and planetary nebula distances | Published facts, cited per row | Distances in NightCrate's `dso_augment.csv` for Messier and Caldwell objects: Baumgardt, H. & Vasiliev, E. 2021, MNRAS 505, 5957 (globular clusters, Gaia EDR3); Hunt, E.L. & Reffert, S. 2023, A&A 673, A114 (open clusters, Gaia DR3; VizieR J/A+A/673/A114); González-Santamaría, I. et al. 2021, A&A 656, A51, and Chornay, N. & Walton, N.A. 2021, A&A 656, A110 (planetary nebulae, Gaia EDR3). A few objects cite their own papers in the file's notes. Compiled into NightCrate's file; nothing is fetched. |
| [d3-celestial](https://github.com/ofrohn/d3-celestial) sky data | BSD-3-Clause | Copyright (c) 2015, Olaf Frohn. The sky chart's constellation stick figures and name positions, from d3-celestial 0.7.35's data files. The sky chart's data is converted by `backend/scripts/build_sky_data.py` and ships with the app in `frontend/src/data/sky/`, with `LICENSE-d3-celestial.txt` and `SOURCES.md`. The converted `sky.json` is CC BY-SA 4.0, because it adapts the HYG and Stellarium data below. |
| [HYG database](https://codeberg.org/astronexus/hyg) v4.4 | CC BY-SA 4.0 ([licence](https://creativecommons.org/licenses/by-sa/4.0/)) | David Nash, [The Astronomy Nexus](https://www.astronexus.com/hyg). The sky chart's star positions and magnitudes, to magnitude 6, plus Mira for the Cetus figure; rounded, with stars at the same position merged. Most of HYG's positions come from ESA's Hipparcos mission. Credit: ESA (ESA 1997, *The Hipparcos and Tycho Catalogues*, ESA SP-1200). A few double-star components come from the Yale Bright Star and Gliese catalogues instead. |
| Constellation boundaries ([Stellarium](https://github.com/Stellarium/stellarium) modern sky culture) | CC BY-SA 4.0 ([licence](https://creativecommons.org/licenses/by-sa/4.0/)) | Stellarium contributors. The IAU constellation boundaries in B1875 coordinates, from Patrick Barbier's `edges_18`. Precessed to J2000 for the sky chart, then sampled and simplified so the drawn lines stay within 6″ of the true boundaries. |
| [IAU Catalog of Star Names](https://exopla.net/star-names/modern-iau-star-names/) | The IAU WGSN describes the names as public domain; the catalogue file states Creative Commons Attribution | IAU Working Group on Star Names. The sky chart's star names, for named stars to magnitude 3.5, matched by Hipparcos number. |
| IAU constellation figures | CC BY 4.0 ([licence](https://creativecommons.org/licenses/by/4.0/)) | IAU and Sky & Telescope magazine (Roger Sinnott & Rick Fienberg), with patterns by Alan MacRobert. The sky chart's stick figures, through d3-celestial, with line modifications by Olaf Frohn and converted for NightCrate (rounded, joined to stars). |
| [50 MGC](https://github.com/davidohlson/50MGC) | CDS public | Ohlson, D. et al. 2024, AJ 167, 31 (J/AJ/167/31). Galaxy distance augmenter, fetched at runtime from the author's GitHub mirror. |
| [Wikidata](https://www.wikidata.org/) | CC0-1.0 | External reference IDs (Wikipedia, SIMBAD) via SPARQL, fetched at runtime. |
| [Open-Meteo](https://open-meteo.com/) | Attribution required — see [their license](https://open-meteo.com/en/license) | Weather, ECMWF and air-quality forecast data, queried at runtime. |
| [DSS2 colour HiPS (CDS)](https://alasky.cds.unistra.fr/DSS/DSSColor) | CDS terms | Digitized Sky Survey imagery (STScI/NASA; colour HiPS by CDS), fetched at runtime as HiPS tiles from CDS (alasky) or ESA's ESASky mirror and cached locally. |

### Methods and prior work

The built-in plate solver uses 4-star geometric hashing and Bayesian verification
following Lang et al. (2010, *AJ* 139, 1782), and the TAN projection described by
Calabretta & Greisen (2002). The design was informed by the open-source
[Seti Astro Suite Pro](https://github.com/SetiAstro/setiastrosuitepro) (GPL-3.0)
and [astrometry.net](https://github.com/dstndstn/astrometry.net) (GPL-3).
NightCrate's implementation is its own and copies no code from either project.
