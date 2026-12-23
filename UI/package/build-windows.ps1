param(
    [ValidatePattern('^(0[1-9]|1[0-2])\.(0[1-9]|[12][0-9]|3[01])\.([01][0-9]|2[0-3])$')]
    [string] $Version = ([DateTimeOffset]::UtcNow.ToOffset([TimeSpan]::FromHours(8)).ToString('MM.dd.HH', [Globalization.CultureInfo]::InvariantCulture)),
    [string] $EngineRoot,
    [string] $OutputDirectory = (Join-Path $PSScriptRoot '../dist'),
    [string] $QtRoot = 'E:/Qt/6.11.1/mingw_64',
    [string] $MinGwRoot = 'E:/Qt/Tools/mingw1310_64',
    [string] $HostPython = 'C:/Python314/python.exe',
    [string] $Nsis = 'C:/Program Files (x86)/NSIS/makensis.exe',
    [string] $DownloadCache = (Join-Path $env:LOCALAPPDATA 'Temp/shipqt-packaging-inputs')
)

$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
if (!$EngineRoot) {
    $EngineRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
    $repo = Join-Path $EngineRoot 'ziniao-shipping-automation'
    if (!(Test-Path -LiteralPath (Join-Path $EngineRoot 'config.example.yaml')) -and
        (Test-Path -LiteralPath (Join-Path $repo 'config.example.yaml'))) {
        $EngineRoot = $repo
    }
}
$engineSource = (Resolve-Path -LiteralPath $EngineRoot).Path
$uiSource = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../ui')).Path
$qtBin = Join-Path $QtRoot 'bin'
$makeBin = Join-Path $MinGwRoot 'bin'
$qmake = Join-Path $qtBin 'qmake.exe'
$deploy = Join-Path $qtBin 'windeployqt.exe'
$make = Join-Path $makeBin 'mingw32-make.exe'
foreach ($program in @($qmake, $deploy, $make, $HostPython, $Nsis)) {
    if (!(Test-Path -LiteralPath $program -PathType Leaf)) {
        throw "找不到构建工具 $program"
    }
}

function Invoke-BuildTool {
    param([string] $Program, [string[]] $ArgumentList)
    & $Program @ArgumentList
    if ($LASTEXITCODE -ne 0) {
        throw "$Program 退出码为 $LASTEXITCODE"
    }
}

$buildRoot = Join-Path $env:TEMP ('shipqt-release-' + [guid]::NewGuid().ToString('N'))
$build = Join-Path $buildRoot 'build'
$stage = Join-Path $buildRoot 'payload'
$engine = Join-Path $stage 'engine'
$licenses = Join-Path $stage 'licenses'
New-Item -ItemType Directory -Path @($build, $engine, $licenses, $DownloadCache, $OutputDirectory) -Force | Out-Null
New-Item -ItemType Junction -Path (Join-Path $buildRoot 'source') -Target $uiSource | Out-Null
$outputRoot = (Resolve-Path -LiteralPath $OutputDirectory).Path
$installer = Join-Path $outputRoot "ShipmentWorkbench-$Version-x64-Setup.exe"
$manifest = Join-Path $buildRoot 'uninstall-files.nsh'
Write-Output "STAGING_ROOT=$buildRoot"

$qtVersion = (& $qmake -query QT_VERSION).Trim()
if ($LASTEXITCODE -ne 0 -or $qtVersion -notmatch '^6\.\d+\.\d+$') {
    throw '无法确定 Qt 6 版本'
}
$previousPath = $env:PATH
$env:PATH = "$qtBin;$makeBin;$previousPath"
try {
    Push-Location -LiteralPath $build
    try {
        Invoke-BuildTool $qmake @('-spec', 'win32-g++', '../source/ui.pro', 'CONFIG+=release', 'CONFIG-=debug', 'CONFIG-=debug_and_release')
        Invoke-BuildTool $make @('-j4')
    } finally {
        Pop-Location
    }

    $executable = Join-Path $stage 'ShipmentWorkbench.exe'
    Copy-Item -LiteralPath (Join-Path $build 'ui.exe') -Destination $executable
    Invoke-BuildTool $deploy @(
        '--release', '--no-translations', '--no-opengl-sw',
        '--no-system-d3d-compiler', '--no-system-dxc-compiler', '--no-ffmpeg',
        '--skip-plugin-types', 'generic,imageformats,iconengines',
        '--exclude-plugins', 'qdirect2d,qoffscreen,qminimal', $executable
    )
} finally {
    $env:PATH = $previousPath
}

$pythonZip = Join-Path $DownloadCache 'python-3.14.3-embed-amd64.zip'
if (!(Test-Path -LiteralPath $pythonZip -PathType Leaf)) {
    Invoke-WebRequest -Uri 'https://www.python.org/ftp/python/3.14.3/python-3.14.3-embed-amd64.zip' -OutFile $pythonZip
}
Invoke-BuildTool $HostPython @(
    '-B', (Join-Path $PSScriptRoot 'assemble_python.py'),
    '--embed-zip', $pythonZip, '--output', (Join-Path $stage 'python')
)

$engineFiles = @(
    '001刷仓库.py', '002输出报关单.py', '003输出上传文件.py',
    'ziniao_login.py', 'shipment_ide.py', 'shipment_handoff.py',
    'shipment_product_index.py', 'shipment_browser_login.py', 'split_declaration.py',
    'lingxing_packing_list.py', 'western_remote_warehouses.json',
    'config.example.yaml', '报关文件/001.py', '推送文件/001.py'
)
foreach ($relative in $engineFiles) {
    $destination = Join-Path $engine $relative
    New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $engineSource $relative) -Destination $destination
}
Copy-Item -LiteralPath (Join-Path $PSScriptRoot '使用说明.txt') -Destination $stage

$qtLicenses = Join-Path $DownloadCache "qt-$qtVersion-licenses"
New-Item -ItemType Directory -Path $qtLicenses -Force | Out-Null
foreach ($name in @('GPL-3.0-only.txt', 'LGPL-3.0-only.txt')) {
    $file = Join-Path $qtLicenses $name
    if (!(Test-Path -LiteralPath $file -PathType Leaf)) {
        Invoke-WebRequest -Uri "https://raw.githubusercontent.com/qt/qtbase/v$qtVersion/LICENSES/$name" -OutFile $file
    }
    Copy-Item -LiteralPath $file -Destination (Join-Path $licenses "Qt-$name")
}
foreach ($relative in @('gcc/COPYING3', 'gcc/COPYING.RUNTIME', 'mingw-w64/COPYING.MinGW-w64-runtime.txt')) {
    $name = $relative.Replace('/', '-')
    Copy-Item -LiteralPath (Join-Path $MinGwRoot "licenses/$relative") -Destination (Join-Path $licenses $name)
}
$minor = ($qtVersion -split '\.')[0..1] -join '.'
$qtSource = "https://download.qt.io/official_releases/qt/$minor/$qtVersion/submodules/qtbase-everywhere-src-$qtVersion.tar.xz"
$thirdParty = @"
Qt Base $qtVersion is distributed as shared libraries under the GNU LGPL v3.
Corresponding Qt source: $qtSource
MinGW-w64 and GCC runtime licenses are included in this directory.
The embedded CPython license is in python\LICENSE.txt.
Python package notices are in python\Lib\site-packages beside each distribution.
"@
[IO.File]::WriteAllText((Join-Path $licenses 'Third-party.txt'), $thirdParty, $utf8)

$files = Get-ChildItem -LiteralPath $stage -Recurse -File -Force
$directories = Get-ChildItem -LiteralPath $stage -Recurse -Directory -Force | Sort-Object { $_.FullName.Length } -Descending
$uninstallLines = @(
    foreach ($file in $files) {
        $relative = [IO.Path]::GetRelativePath($stage, $file.FullName).Replace('$', '$$')
        'Delete "$INSTDIR\{0}"' -f $relative
    }
    foreach ($folder in $directories) {
        $relative = [IO.Path]::GetRelativePath($stage, $folder.FullName).Replace('$', '$$')
        'RMDir "$INSTDIR\{0}"' -f $relative
    }
)
[IO.File]::WriteAllLines($manifest, $uninstallLines, $utf8)
$pendingSetup = Join-Path $outputRoot ('.shipqt-' + [guid]::NewGuid().ToString('N') + '.exe')
try {
    Invoke-BuildTool $Nsis @(
        '/V2', '/INPUTCHARSET', 'UTF8', "/DSTAGE=$stage", "/DOUTPUT=$pendingSetup", "/DUNINSTALL_MANIFEST=$manifest",
        "/DVERSION=$Version", (Join-Path $PSScriptRoot 'ShipmentWorkbench.nsi')
    )
    [IO.File]::Move($pendingSetup, $installer, $true)
} finally {
    if (Test-Path -LiteralPath $pendingSetup -PathType Leaf) {
        Remove-Item -LiteralPath $pendingSetup
    }
}

Write-Output "PAYLOAD=$stage"
Write-Output "UNINSTALL_MANIFEST=$manifest"
Write-Output "INSTALLER=$installer"
Get-Item -LiteralPath $installer | Format-List Name, Length
