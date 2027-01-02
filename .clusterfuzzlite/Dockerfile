# ClusterFuzzLite's Python builder: Atheris, PyInstaller and libFuzzer.
# Pinned by digest (OpenSSF Scorecard's Pinned-Dependencies); Dependabot's
# docker entry for this directory moves the digest.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:df8f31d2589f479fbbdebd68b4fac05a05d38c7f23fa5905d88a5f0267ca5592

COPY . $SRC/igni-core
WORKDIR $SRC/igni-core
COPY .clusterfuzzlite/build.sh $SRC/
