# Full run, evaluation and code.zip. Needs ANTHROPIC_API_KEY in .env or the environment.
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = 'utf-8'
function Invoke-Step { python @args; if ($LASTEXITCODE -ne 0) { throw "failed: python $args" } }

Invoke-Step code/main.py
Invoke-Step code/main.py --input sample_marketing_requests.csv --out code/cache/sample_agent.csv
Invoke-Step code/evaluation/main.py --samples code/cache/sample_agent.csv

if (Test-Path submission-stage) { Remove-Item submission-stage -Recurse -Force }
New-Item -ItemType Directory submission-stage/evaluation, submission-stage/traces | Out-Null
Copy-Item code/main.py, code/tools.py, code/requirements.txt, code/README.md submission-stage
Copy-Item code/evaluation/main.py, code/evaluation/evaluation.md, code/evaluation/usage_report.md submission-stage/evaluation
# traces for the scored requests only, not the sample ones
Import-Csv dataset/marketing_requests.csv | ForEach-Object { Copy-Item "code/traces/$($_.case_id).json" submission-stage/traces }
# inside the zip, code/ is the root, so the README commands drop that prefix
(Get-Content submission-stage/README.md -Raw).Replace('python code/', 'python ').Replace('pip install -r code/', 'pip install -r ').Replace(' code/cache/', ' cache/') |
    Set-Content submission-stage/README.md -NoNewline
Compress-Archive -Path submission-stage/* -DestinationPath code.zip -Force
Get-Item output.csv, code.zip | Select-Object Name, Length
