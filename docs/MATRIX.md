# Verification matrix

The authoritative table is in the [README](../README.md#supported-systems) (generated from the latest green CI run).
Status words are defined in [TESTING.md](TESTING.md). Add a combination by editing `docker/matrix.txt`
(source-target pairs) or the image list in `.github/workflows/distro-matrix.yml`, and keep the README table honest.

Known limits: openSUSE Tumbleweed is not in CI (the image has no `sh`, so it cannot be a job container, and its
mirrors are flaky); Leap 16.1 had inconsistent repositories, so Leap 15.6 is used. The Artix source is simulated
(there is no official Artix container image).
