# Releasing afd

The [release workflow](../.github/workflows/release.yml) publishes to PyPI and GitHub Releases.
It is a dry run unless you tick both **execute** and **yes**: it builds the packages, checks
them, installs the wheel and stops.

The PyPI package is called `allience-frontier-dlp`, because `afd` is taken there. The command
is still `afd`.

## Once

1. Create an environment named `pypi` in the repository settings. Add yourself as a required
   reviewer if you want a second confirmation.
2. On PyPI, open [Publishing](https://pypi.org/manage/account/publishing/) and add a pending
   publisher: project `allience-frontier-dlp`, owner `VeigaPunk`, repository
   `allience-frontier-dlp`, workflow `release.yml`, environment `pypi`. No token is needed.
   A pending publisher does not reserve the name.

## Each release

1. Raise `__version__` in `afd/__init__.py` and merge it.
2. Run the workflow from `main` without ticking anything, and read the summary.
3. Run it again with both boxes ticked.

People then install it with `pipx install allience-frontier-dlp`. They still need `ffmpeg` and
`pactl` from their distribution.

A version can never be uploaded to PyPI twice. If the GitHub step fails after PyPI worked,
re-run only the failed job.
