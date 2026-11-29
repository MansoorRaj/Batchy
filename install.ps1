# yt-dlp web UI bootstrapper
# Run with:  irm https://raw.githubusercontent.com/MansoorRaj/Batchy/main/install.ps1 | iex

function Invoke-YtdlMenu {
    $RepoRaw = "https://raw.githubusercontent.com/MansoorRaj/Batchy/main"
    $ScriptName = "ytdl_web.py"
    $PythonVersion = "3.12.10"   # used only by the python.org fallback installer

    $ErrorActionPreference = "Stop"
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    $ProgressPreference = "SilentlyContinue"   # makes Invoke-WebRequest much faster on PS 5.1

    $Home_ = Join-Path $env:LOCALAPPDATA "ytdl_menu"
    $Venv = Join-Path $Home_ "venv"
    $Script = Join-Path $Home_ $ScriptName
    $LogFile = Join-Path $Home_ "install.log"
    New-Item -ItemType Directory -Force -Path $Home_ | Out-Null

    # ---- install log: every native command, its exit code and output ---------
    if ((Test-Path $LogFile) -and ((Get-Item $LogFile).Length -gt 1MB)) {
        Move-Item -Force $LogFile "$LogFile.old"
    }
    function Write-Log([string]$Message) {
        try { Add-Content -Path $LogFile -Value ("{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $Message) -Encoding UTF8 } catch { }
    }
    Write-Log "=== Batchy install run ==="

    # Runs a native command without PS 5.1 turning its stderr output into a terminating error.
    # Logs the command, exit code and output. Returns the exit code.
    function Run-Native {
        param([string]$Exe, [string[]]$ArgList)
        $old = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $text = ""
        try { $text = (& $Exe @ArgList 2>&1 | Out-String) }
        catch { $text = "exception: $($_.Exception.Message)" }
        finally { $ErrorActionPreference = $old }
        $code = $LASTEXITCODE
        if ($text.Length -gt 8000) { $text = $text.Substring(0, 8000) + "...[truncated]" }
        Write-Log ("RUN {0} {1}`n  exit={2}`n{3}" -f $Exe, ($ArgList -join " "), $code, $text.TrimEnd())
        return $code
    }

    function Refresh-Path {
        $env:Path = [Environment]::GetEnvironmentVariable("Path", "Machine") + ";" +
                    [Environment]::GetEnvironmentVariable("Path", "User")
    }

    function Test-Python($exe) {
        try {
            $code = Run-Native $exe @("-c", "import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)")
            return ($code -eq 0)
        } catch { return $false }
    }

    function Find-Python {
        $candidates = @("python", "python3")
        $candidates += Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending | ForEach-Object { $_.FullName }
        foreach ($c in $candidates) {
            if ((Get-Command $c -ErrorAction SilentlyContinue) -and (Test-Python $c)) { return $c }
        }
        return $null
    }

    # True only if a JavaScript runtime exists AND actually runs (not just a Store alias stub).
    function Test-JsRuntime {
        foreach ($name in @("deno", "node")) {
            if (Get-Command $name -ErrorAction SilentlyContinue) {
                if ((Run-Native $name @("--version")) -eq 0) { return $true }
            }
        }
        return $false
    }

    # ---- 1. Python (winget first, then the official installer) --------------
    $py = Find-Python
    if (-not $py) {
        Write-Host "Python 3.10+ not found - installing..." -ForegroundColor Cyan
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            Run-Native "winget" @("install", "-e", "--id", "Python.Python.3.12", "--scope", "user",
                "--silent", "--accept-package-agreements", "--accept-source-agreements") | Out-Null
            Refresh-Path
            $py = Find-Python
        }
        if (-not $py) {
            Write-Host "Using the official python.org installer..." -ForegroundColor Yellow
            $installer = Join-Path $env:TEMP "python-installer.exe"
            try {
                Invoke-WebRequest "https://www.python.org/ftp/python/${PythonVersion}/python-${PythonVersion}-amd64.exe" `
                    -OutFile $installer -UseBasicParsing
                $sig = Get-AuthenticodeSignature $installer
                if ($sig.Status -ne "Valid" -or $sig.SignerCertificate.Subject -notmatch "Python Software Foundation") {
                    throw "the installer does not carry a valid Python Software Foundation signature"
                }
                $proc = Start-Process $installer -Wait -PassThru `
                    -ArgumentList "/quiet", "InstallAllUsers=0", "PrependPath=1", "Include_tcltk=1"
                Write-Log "python.org installer exit code $($proc.ExitCode)"
            } catch {
                Write-Log "python.org installer failed: $($_.Exception.Message)"
                Write-Host "python.org installer failed: $($_.Exception.Message)" -ForegroundColor Yellow
            } finally {
                Remove-Item $installer -ErrorAction SilentlyContinue
            }
            Refresh-Path
            $py = Find-Python
        }
        if (-not $py) { throw "Python install failed. Install Python 3.10+ from python.org and rerun. Details: $LogFile" }
    }

    # ---- 2. JS runtime (YouTube needs Deno or Node) -------------------------
    if (-not (Test-JsRuntime)) {
        $hasJs = $false
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            foreach ($id in @("DenoLand.Deno", "OpenJS.NodeJS.LTS")) {
                Write-Host "Installing $id (JavaScript runtime needed for YouTube)..." -ForegroundColor Cyan
                Run-Native "winget" @("install", "-e", "--id", $id, "--silent",
                    "--accept-package-agreements", "--accept-source-agreements") | Out-Null
                Refresh-Path
                if (Test-JsRuntime) { $hasJs = $true; break }
            }
        }
        if (-not $hasJs) {
            Write-Host "Warning: no working JavaScript runtime (Deno or Node.js) found - some YouTube videos may fail. Details: $LogFile" -ForegroundColor Yellow
        }
    }

    # ---- 2b. aria2c (fast downloads) via winget, which checks the package hash itself ----
    if (-not (Get-Command aria2c -ErrorAction SilentlyContinue) -and (Get-Command winget -ErrorAction SilentlyContinue)) {
        Write-Host "Installing aria2c (fast downloads)..." -ForegroundColor Cyan
        Run-Native "winget" @("install", "-e", "--id", "aria2.aria2", "--silent",
            "--accept-package-agreements", "--accept-source-agreements") | Out-Null
        Refresh-Path
        $links = Join-Path $env:LOCALAPPDATA "Microsoft\WinGet\Links"   # where winget puts portable-app shims
        if (-not (Get-Command aria2c -ErrorAction SilentlyContinue) -and (Test-Path $links)) { $env:Path += ";$links" }
        if (-not (Get-Command aria2c -ErrorAction SilentlyContinue)) {
            Write-Host "aria2c could not be installed - Batchy will use the standard downloader. Details: $LogFile" -ForegroundColor Yellow
        }
    }

    # ---- 3. Virtual environment + yt-dlp ------------------------------------
    $venvPy = Join-Path $Venv "Scripts\python.exe"
    if (-not (Test-Path $venvPy)) {
        Write-Host "Creating environment..." -ForegroundColor Cyan
        $code = Run-Native $py @("-m", "venv", $Venv)
        if ($code -ne 0 -or -not (Test-Path $venvPy)) { throw "Could not create the virtual environment. Details: $LogFile" }
    }

    Write-Host "Installing/updating yt-dlp (first run can take a minute)..." -ForegroundColor Cyan
    $code = Run-Native $venvPy @("-m", "pip", "install", "--upgrade", "--disable-pip-version-check", "yt-dlp[default,curl-cffi]")
    if ($code -ne 0) {
        Write-Host "Retrying without curl-cffi..." -ForegroundColor Yellow
        $code = Run-Native $venvPy @("-m", "pip", "install", "--upgrade", "--disable-pip-version-check", "yt-dlp[default]")
        if ($code -ne 0) { throw "pip could not install yt-dlp. Details: $LogFile" }
    }

    # ---- 4. Fetch + verify the latest app script (fall back to cached copy) --
    # The script is downloaded to a temp file, checked against ytdl_web.py.sha256 from the
    # repo, syntax-checked, and only then moved over the cached copy. Any failure keeps the
    # previously working script.
    $tmp = "$Script.download"
    try {
        $stamp = [DateTime]::UtcNow.Ticks   # cache-buster; braces matter: PowerShell treats $Name? as a variable name
        Invoke-WebRequest "${RepoRaw}/${ScriptName}?t=${stamp}" -OutFile $tmp -UseBasicParsing
        $resp = Invoke-WebRequest "${RepoRaw}/${ScriptName}.sha256?t=${stamp}" -UseBasicParsing
        $text = if ($resp.Content -is [byte[]]) { [Text.Encoding]::UTF8.GetString($resp.Content) } else { [string]$resp.Content }
        $expected = ($text.Trim() -split '\s+')[0].ToLower()
        if ($expected -notmatch '^[0-9a-f]{64}$') { throw "the checksum file is missing or malformed" }
        $actual = (Get-FileHash $tmp -Algorithm SHA256).Hash.ToLower()
        if ($actual -ne $expected) { throw "checksum mismatch (expected $expected, got $actual)" }
        $code = Run-Native $venvPy @("-c", "import ast,sys; ast.parse(open(sys.argv[1], encoding='utf-8').read())", $tmp)
        if ($code -ne 0) { throw "the downloaded script is not valid Python" }
        Move-Item -Force $tmp $Script
        Write-Log "Installed verified $ScriptName (sha256 $actual)"
    } catch {
        Remove-Item $tmp -ErrorAction SilentlyContinue
        Write-Log "Script update failed: $($_.Exception.Message)"
        if (-not (Test-Path $Script)) { throw "Could not download a verified ${ScriptName}: $($_.Exception.Message)" }
        Write-Host "Could not install the latest script ($($_.Exception.Message)) - using cached copy." -ForegroundColor Yellow
    }

    # ---- 5. Run the web UI (opens in your browser; Ctrl+C or the Quit button stops it)
    Write-Host "Starting the web UI..." -ForegroundColor Green
    $ErrorActionPreference = "Continue"
    & $venvPy $Script
}

try { Invoke-YtdlMenu } catch {
    Write-Host "Error: $($_.Exception.Message)" -ForegroundColor Red
    try {
        Add-Content -Path (Join-Path $env:LOCALAPPDATA "ytdl_menu\install.log") `
            -Value ("{0:yyyy-MM-dd HH:mm:ss}  ERROR {1}" -f (Get-Date), $_.Exception.Message)
    } catch { }
}
