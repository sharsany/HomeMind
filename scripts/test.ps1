# Run HomeMind's tests on Windows.
# Home Assistant's test harness imports the Linux-only modules fcntl and
# resource; scripts/win_stubs provides harmless stand-ins for them.
$root = Split-Path -Parent $PSScriptRoot
$env:PYTHONPATH = Join-Path $PSScriptRoot "win_stubs"
& (Join-Path $root ".venv\Scripts\python.exe") -m pytest -p no:cacheprovider @args
exit $LASTEXITCODE
