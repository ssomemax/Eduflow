# Tests

This folder holds the unit, integration, reliability, calibration, and demo tests. Run the full suite from the repository root in Windows PowerShell:

```powershell
.\.venv\Scripts\python.exe -B -m pytest -q -p no:cacheprovider -o asyncio_default_fixture_loop_scope=function
```

The D5 evaluation regression imports the optional dense-retrieval runtime, which includes PyTorch. Install it from the [demo runbook](../docs/DEMO_RUNBOOK.md) first.
