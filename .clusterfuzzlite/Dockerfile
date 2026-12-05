# ClusterFuzzLite's Python builder: Atheris, PyInstaller and libFuzzer.
# Pinned by digest (OpenSSF Scorecard's Pinned-Dependencies); Dependabot's
# docker entry for this directory moves the digest.
FROM gcr.io/oss-fuzz-base/base-builder-python@sha256:0a99205a0f4be030a6fe64ac4f698156cd34a61f763acb195f9f410dfe254cff

COPY . $SRC/igni-core
WORKDIR $SRC/igni-core
COPY .clusterfuzzlite/build.sh $SRC/
