# Releasing

This page is for the maintainer who cuts a release of `sureforge-1min`. It
covers the version, the build, the checks and the steps that only the owner
can do. Nothing here is done by a pull request: a merge to `main` is not a
release, and a release is not made by an agent.

## Choose the version

The version lives in one place, `project.version` in `pyproject.toml`. The
package (`one-min-ai-gateway`), the command (`sureforge-1min`) and the tag
(`v${version}`) all carry it.

- A new way of using the program (a new command, a new setting, a changed
  answer) gets a larger minor number: `0.1.1` becomes `0.2.0`.
- A change that only repairs a fault keeps the minor number and grows the
  last number: `0.1.1` becomes `0.1.2`.
- A change that breaks the way the program is used needs the owner's word
  before the number is chosen.
- The number of the running program is the one of the installed package:
  `sureforge-1min --version` prints it, and `GET /healthz` answers it.

The tag and the package version must be the same. The Homebrew formula reads
its version from the tag and its test block compares it with the version the
command prints, so a tag that does not match the package breaks the install.

## Build

A release is built from a clean checkout of the tag, never from a working
tree:

```sh
git clone https://github.com/SureForgeTech/sureforge-1min.git
cd sureforge-1min
git checkout v0.1.2
python3.12 -m venv .venv
. .venv/bin/activate
pip install build
python -m build
```

The build writes `dist/one_min_ai_gateway-0.1.2-py3-none-any.whl` and the
source tarball `dist/one_min_ai_gateway-0.1.2.tar.gz`. The GitHub source
tarball of the tag (`https://github.com/SureForgeTech/sureforge-1min/archive/refs/tags/v0.1.2.tar.gz`)
is what the Homebrew formula installs, because the package is not published
to PyPI.

## Check

Run the checks of the repository first:

```sh
bin/validate
```

That is the four steps of `.github/workflows/ci.yml`: `ruff check .`,
`ruff format --check .`, `mypy .` and `pytest`.

Then check the built package, not the source tree: install it into an empty
folder away from the clone and use it from there.

```sh
python3.12 -m venv /tmp/sureforge-check
/tmp/sureforge-check/bin/pip install dist/one_min_ai_gateway-0.1.2-py3-none-any.whl
cd /tmp
/tmp/sureforge-check/bin/sureforge-1min --version
/tmp/sureforge-check/bin/sureforge-1min --help
```

Both answers must come without a key, without a setting and without the
network. Then start the gateway against a mock of the upstream and make one
request with it, as `tests/test_packaging.py` does.

## What the owner does by hand

1. Merge the reviewed pull request to `main`. Every merge publishes the
   container image `ghcr.io/sureforgetech/sureforge-1min`.
2. Raise the version in `pyproject.toml` and write the notes of the release
   into `CHANGELOG.md`:
   ```sh
   python scripts/changelog.py assemble
   ```
   The notes of `changelog.d/` are folded into the `## Unreleased` section
   and their files are removed.
3. Commit that, merge it, and tag the result. A tag push publishes the
   container image under the version:
   ```sh
   git tag -a v0.1.2 -m "v0.1.2"
   git push origin v0.1.2
   ```
4. Make the GitHub release of the tag, with the notes of `CHANGELOG.md` as
   its text. There is no release for `v0.1.1` yet: the tag was pushed, but
   the release was never written.
5. Write the formula in `SureForgeTech/homebrew-tap` and open a pull
   request there. The formula installs the source tarball of the tag, so it
   needs its checksum:
   ```sh
   curl -fsSL https://github.com/SureForgeTech/sureforge-1min/archive/refs/tags/v0.1.2.tar.gz | shasum -a 256
   ```
   The Python packages the program needs are pinned in the formula with
   their own checksums. Their versions are the ones of
   `requirements-container.txt`, the lock file of the container.
6. The tap CI installs every formula of the tap and runs its test block. The
   pull request is merged when that run is green.
7. After the merge, `brew update` on the machines of the users makes
   `brew install sureforgetech/tap/sureforge-1min` answer the new version.
