# Print a client configuration without touching client files or starting the server.
[CmdletBinding()]
param([string]$PythonPath)
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$python = if ($PythonPath) { $PythonPath } else { Join-Path $root '.venv\Scripts\python.exe' }
$entry = Join-Path $root 'run.py'
foreach ($file in @($python, $entry)) {
    if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
        throw 'Install the virtual environment in .venv in the checkout first.'
    }
}
@{
    mcpServers = @{
        xfield = @{
            command = (Resolve-Path -LiteralPath $python).Path
            args = @('-B', '-X', 'utf8', $entry, '--mode', 'simulate', '--manual')
        }
    }
} | ConvertTo-Json -Depth 5
