# Debian and Ubuntu packages

For owners, how to build and use them is in
[docs/guides/debian-packages.md](../docs/guides/debian-packages.md). This page
is for whoever changes them.

```bash
python3 packaging/build_deb.py          # writes dist/deb/*.deb
```

| Here | What it is |
|---|---|
| `build_deb.py` | the build script: lays out each package and runs `dpkg-deb` |
| `lcsas-core/`, `lcsas-burner/`, `lcsas/` | each package's `control` file and its own files |
| `copyright`, `lcsas/copyright-rustic` | the licenses |
| `smoke-test` | installs, uses and removes the packages in a throwaway container |

Nothing is written down twice. The version comes from `pyproject.toml`
(`1.0.0rc17` becomes `1.0.0~rc17`, which dpkg sorts before `1.0.0`), the
oldest Python too, the oldest xorriso and dvdisaster from
`src/lcsas/burn/tool_versions.py`, and rustic with its hash from
`recovery/UPSTREAM.sha256`.

Where things go, and why:

- The code is in `/usr/share/lcsas/src`, not in a Python module folder, so it
  meets no copy that `pip` installed.
- rustic is `/usr/lib/lcsas/bin/rustic`, with the command `lcsas-rustic`. No
  package owns a file named `rustic` on `PATH`, so it cannot clash with one
  the owner installed. `/usr/bin/lcsas` puts that folder first on `PATH` for
  itself only.
- The examples are in `/usr/share/lcsas/examples`, not in `/usr/share/doc`,
  which the Debian and Ubuntu container images drop.
- There is no `__init__.py` in this folder: `packaging` is also the name of a
  Python module that pytest and pip import.

Decisions:

- **Debian 12:** `apt` refuses `lcsas` there, for its dvdisaster 0.79.5;
  `lcsas-core` and `lcsas-burner` install. Bundling a dvdisaster of our own is
  the alternative, and is still open.
- **Release rule:** `.github/workflows/packages.yml` builds and tests the
  packages and keeps none of them. They are attached to a release only from
  v1.0.0 on, by hand, and only when the owner says so, each time. There is no
  Debian archive, no PPA and no PyPI upload.
