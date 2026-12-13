param(
    [string]$Path,
    # The caller (src/api/clinical_exams.py) passes its own limits; these are the fallbacks.
    [long]$MaxBytes = 10MB,
    [int]$MaxPages = 16,
    [int]$MaxSide = 2000,
    [long]$JpegAboveBytes = 1500000,
    [long]$MaxPageBytes = 3MB,
    [long]$MaxTotalBytes = 12MB
)

# Writes "pages <count>" and then one "page <number> <png|jpeg> <base64>" line per rendered
# page to standard output. Page images stay in memory and are never written to disk.

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'

try {
    if (-not $Path -or $Path -notmatch '^[A-Za-z]:[\\/]' -or $MaxBytes -lt 1 -or $MaxPages -lt 1 -or
        $MaxSide -lt 200 -or $MaxPageBytes -lt 1 -or $MaxTotalBytes -lt 1) {
        exit 2
    }
    $pdfPath = [IO.Path]::GetFullPath($Path)
    $fileInfo = [IO.FileInfo]::new($pdfPath)
    if (-not $fileInfo.Exists -or $fileInfo.Extension -ne '.pdf' -or $fileInfo.Length -gt $MaxBytes) {
        exit 2
    }

    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $storageType = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
    $pdfType = [Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $optionsType = [Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime]
    $streamType = [Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
    $encoderType = [Windows.Graphics.Imaging.BitmapEncoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]

    $taskMethods = [System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Length -eq 1
    }
    $operationMethod = $taskMethods | Where-Object {
        $_.IsGenericMethodDefinition -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    } | Select-Object -First 1
    $actionMethod = $taskMethods | Where-Object {
        -not $_.IsGenericMethod -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
    } | Select-Object -First 1

    function Wait-WinRtOperation($Operation, [Type]$ResultType) {
        $task = $operationMethod.MakeGenericMethod($ResultType).Invoke($null, @($Operation))
        return $task.GetAwaiter().GetResult()
    }

    function Get-PageImage($Page, [bool]$Jpeg) {
        $stream = $null
        $reader = $null
        $buffer = $null
        try {
            $options = $optionsType::new()
            $size = $Page.Size
            $scale = $MaxSide / [Math]::Max($size.Width, $size.Height)
            $options.DestinationWidth = [uint32][Math]::Max(1, [Math]::Floor($size.Width * $scale))
            $options.DestinationHeight = [uint32][Math]::Max(1, [Math]::Floor($size.Height * $scale))
            if ($Jpeg) { $options.BitmapEncoderId = $encoderType::JpegEncoderId }
            $stream = $streamType::new()
            $render = $Page.RenderToStreamAsync($stream, $options)
            $renderTask = $actionMethod.Invoke($null, @($render))
            [void]$renderTask.GetAwaiter().GetResult()
            $reader = [System.IO.WindowsRuntimeStreamExtensions]::AsStreamForRead($stream.GetInputStreamAt(0))
            $buffer = [IO.MemoryStream]::new()
            $reader.CopyTo($buffer)
            return ,$buffer.ToArray()
        } finally {
            if ($null -ne $buffer) { $buffer.Dispose() }
            if ($null -ne $reader) { $reader.Dispose() }
            if ($null -ne $stream) { $stream.Dispose() }
        }
    }

    $file = Wait-WinRtOperation ($storageType::GetFileFromPathAsync($pdfPath)) $storageType
    $document = Wait-WinRtOperation ($pdfType::LoadFromFileAsync($file)) $pdfType
    if ($document.PageCount -eq 0) {
        exit 3
    }
    # Longer documents are rendered up to the page and size limits instead of being refused.
    $pageCount = [Math]::Min([int]$document.PageCount, $MaxPages)
    $lines = [System.Collections.Generic.List[string]]::new()
    $lines.Add("pages $([int]$document.PageCount)")
    $total = [long]0

    for ($pageNumber = 0; $pageNumber -lt $pageCount; $pageNumber++) {
        $page = $document.GetPage([uint32]$pageNumber)
        try {
            # Text pages stay lossless; scanned pages, which make large PNG files, become JPEG.
            $kind = 'png'
            $bytes = Get-PageImage $page $false
            if ($bytes.Length -gt $JpegAboveBytes) {
                $kind = 'jpeg'
                $bytes = Get-PageImage $page $true
            }
        } finally {
            $page.Dispose()
        }
        if ($bytes.Length -gt $MaxPageBytes) {
            exit 4
        }
        if ($total + $bytes.Length -gt $MaxTotalBytes) {
            break
        }
        $total += $bytes.Length
        $lines.Add("page $($pageNumber + 1) $kind $([Convert]::ToBase64String($bytes))")
    }
    if ($lines.Count -lt 2) {
        exit 4
    }

    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    [Console]::Write(($lines -join "`n"))
    exit 0
} catch {
    exit 1
}
