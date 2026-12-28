# Third-party notices for KiCad AI Workbench

**English** · [한국어](THIRD_PARTY_NOTICES.ko.md) · [Installation](README.md)

The workbench source is licensed under the [Apache License 2.0](LICENSE). Third-party tools and packages retain their own licenses. The repository contains installation instructions and dependency declarations. Setup downloads the selected components locally. See [tools/lock.json](tools/lock.json) for pinned tools and [pyproject.toml](pyproject.toml) for Python requirements.

## External tools

| Component | License | How the workbench uses it |
|---|---|---|
| [KiCad 10](https://www.kicad.org/) | GPL-3.0-or-later | Installed separately. The CLI runs `kicad-cli` and a Python interpreter with matching `pcbnew` bindings in child processes with isolated settings and caches. |
| [kicad-happy](https://github.com/aklofas/kicad-happy) | MIT | Setup verifies a pinned archive by SHA-256 and installs it under `tools/kicad-happy` or reuses a matching installation. The CLI runs analysis scripts as child processes. |
| [Freerouting](https://github.com/freerouting/freerouting) | GPL-3.0 | `-WithFreerouting` downloads the JAR and verifies its SHA-256. The router runs in a separate JVM. |
| [Eclipse Temurin JRE](https://adoptium.net/) | GPL-2.0 with Classpath Exception | `-WithFreerouting` downloads and verifies the portable runtime for Freerouting. |

## Direct Python dependencies

| Package | Principal license | Use |
|---|---|---|
| jsonschema | MIT | Job request and PCB specification validation |
| NumPy | BSD-3-Clause | Geometry and geodesic calculations |
| Shapely | BSD-3-Clause | Copper geometry, clearance, and crossing checks |
| pypdf | BSD-3-Clause | PDF text extraction |
| CairoSVG | LGPL-3.0-or-later | Default setup, `[render-cairo]`. Renders PNGs using the Cairo library supplied with KiCad on Windows. |
| kicad-tools | MIT | Optional `-WithAnalysis` or `--with-analysis`, `[analysis]`. Local PCB diagnostics and single-net experiments. |
| PyMuPDF | AGPL-3.0 or Artifex commercial license | Optional `-WithPyMuPDF` or `--with-pymupdf`, `[render-pymupdf]`. Fallback for PNG rendering, PDF text extraction and page counts. |
| pytest, PyYAML | MIT | Development tools, `[dev]` |
| setuptools | MIT | Package build backend |

## Redistribution

Before distributing a virtual environment, toolchain, or installer containing third-party software, check the license files and notices shipped with each included version. Account for transitive dependencies and libraries bundled in wheels. For example, NumPy includes components under additional licenses, and Shapely wheels can include GEOS under LGPL-2.1.

PyMuPDF is excluded from the default installation. For distribution or use in a network service, comply with the applicable AGPL-3.0 terms or obtain an appropriate commercial license from Artifex.
