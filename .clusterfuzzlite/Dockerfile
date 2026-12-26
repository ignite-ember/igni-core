# ClusterFuzzLite's Python builder: Atheris, PyInstaller and libFuzzer.
# Pinned by digest (OpenSSF Scorecard's Pinned-Dependencies); Dependabot's
# docker entry for this directory moves the digest.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:6c53ab0a60763cad8ef18ffa800ec052d5418c0321cd7e851ca8e86358bff3b6

COPY . $SRC/igni-core
WORKDIR $SRC/igni-core
COPY .clusterfuzzlite/build.sh $SRC/
