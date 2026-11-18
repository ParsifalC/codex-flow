$ErrorActionPreference = 'Stop'

function New-Utf8NoBomEncoding { return New-Object -TypeName System.Text.UTF8Encoding -ArgumentList $false }
function Read-Utf8NoBom([string]$Path) { return [System.IO.File]::ReadAllText($Path, (New-Utf8NoBomEncoding)) }

$CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $HOME '.codex' }
$SourceFile = Join-Path (Join-Path $CodexHome 'codex-flow') 'source'
$RepoRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)

$LocalServer = Join-Path $RepoRoot 'apps/chatgpt-mcp/server.py'
if (Test-Path -LiteralPath $LocalServer -PathType Leaf) {
    & python3 $LocalServer @args
    exit $LASTEXITCODE
}

if (Test-Path -LiteralPath $SourceFile -PathType Leaf) {
    $Src = (Read-Utf8NoBom $SourceFile).Trim()
    if ($Src) {
        $InstalledServer = Join-Path $Src 'apps/chatgpt-mcp/server.py'
        if (Test-Path -LiteralPath $InstalledServer -PathType Leaf) {
            & python3 $InstalledServer @args
            exit $LASTEXITCODE
        }
    }
}

throw 'codex-flow-mcp: missing MCP server runtime; reinstall codex-flow'
