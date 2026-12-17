Redact POC - local setup
========================

The source can be opened in any suitable editor. The .vscode folder is optional
editor configuration. The application requires Python and the dependencies in
Redact POC\requirements-poc.txt; Azure Functions uses the separate requirements
in Redact Function\requirements.txt.

For a new checkout, from the repository root in PowerShell:

  python -m venv .venv
  .\.venv\Scripts\python -m pip install -r "Redact POC\requirements-poc.txt"
  .\.venv\Scripts\python -m pip install -r "Redact Function\requirements.txt"
  if (!(Test-Path "Redact POC\.env")) { Copy-Item "Redact POC\.env.example" "Redact POC\.env" }
  if (!(Test-Path "Redact POC\sharepoint-settings.json")) { Copy-Item "Redact POC\sharepoint-settings.example.json" "Redact POC\sharepoint-settings.json" }

To generate the optional synthetic email fixtures, install the additional
dependencies in Redact POC\requirements-synthetic.txt.

Fill in the secrets in .env, and update the pointers in
sharepoint-settings.json when using a different environment. The template
contains the existing environment's non-secret settings, including site and
mailbox details, and should be treated as sensitive. The actual .env and
sharepoint-settings.json remain local and are excluded from Git.

For the optional folder reset tool, also set REDACT_FUNCTION_SUBSCRIPTION,
REDACT_FUNCTION_RESOURCE_GROUP and REDACT_FUNCTION_NAME in .env. These must
identify the Function app whose storage supplies the processing lock.

The example preserves current POC settings, including disabled label checks.
Do not run processing, reset or deployment until the target environment,
permissions and policy have been verified and the operation approved.
