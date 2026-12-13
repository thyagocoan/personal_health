param(
    [string]$Path,
    [string]$Language = 'pt-BR',
    # The caller (src/api/clinical_exams.py) passes its own limits; these are the fallbacks.
    [long]$MaxBytes = 10MB,
    [int]$MaxPages = 16
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$InformationPreference = 'SilentlyContinue'
$WarningPreference = 'SilentlyContinue'

try {
    if (-not $Path -or $Path -notmatch '^[A-Za-z]:[\\/]' -or $MaxBytes -lt 1 -or $MaxPages -lt 1) {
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
    $decoderType = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $pixelFormat = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $alphaMode = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
    $engineType = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
    $resultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]
    $languageType = [Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime]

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

    $recognizerLanguage = $languageType::new($Language)
    $engine = $engineType::TryCreateFromLanguage($recognizerLanguage)
    if ($null -eq $engine) {
        exit 3
    }
    $file = Wait-WinRtOperation ($storageType::GetFileFromPathAsync($pdfPath)) $storageType
    $document = Wait-WinRtOperation ($pdfType::LoadFromFileAsync($file)) $pdfType
    if ($document.PageCount -eq 0) {
        exit 3
    }
    # Longer documents are read up to the page limit instead of being refused.
    $pageCount = [Math]::Min([int]$document.PageCount, $MaxPages)
    $maximumSize = [Math]::Min(1800, [int]$engineType::MaxImageDimension)
    $pageTexts = [System.Collections.Generic.List[string]]::new()

    for ($pageNumber = 0; $pageNumber -lt $pageCount; $pageNumber++) {
        $page = $document.GetPage([uint32]$pageNumber)
        $stream = $null
        $bitmap = $null
        try {
            $options = $optionsType::new()
            $size = $page.Size
            $scale = $maximumSize / [Math]::Max($size.Width, $size.Height)
            $options.DestinationWidth = [uint32][Math]::Max(1, [Math]::Floor($size.Width * $scale))
            $options.DestinationHeight = [uint32][Math]::Max(1, [Math]::Floor($size.Height * $scale))
            $stream = $streamType::new()
            $render = $page.RenderToStreamAsync($stream, $options)
            $renderTask = $actionMethod.Invoke($null, @($render))
            [void]$renderTask.GetAwaiter().GetResult()
            $stream.Seek(0)
            $decoder = Wait-WinRtOperation ($decoderType::CreateAsync($stream)) $decoderType
            $bitmap = Wait-WinRtOperation (
                $decoder.GetSoftwareBitmapAsync($pixelFormat::Bgra8, $alphaMode::Premultiplied)
            ) $bitmapType
            $result = Wait-WinRtOperation ($engine.RecognizeAsync($bitmap)) $resultType
            # Each line keeps its box so src/api/clinical_exams.py can rebuild printed rows.
            # Windows reports the boxes of a slanted scan already straightened.
            $lines = [System.Collections.Generic.List[string]]::new()
            $lines.Add('@ocr-lines')
            foreach ($line in $result.Lines) {
                if ($line.Words.Count -eq 0) { continue }
                $left = [double]::MaxValue; $top = [double]::MaxValue
                $right = 0.0; $bottom = 0.0
                foreach ($word in $line.Words) {
                    $box = $word.BoundingRect
                    $left = [Math]::Min($left, $box.X)
                    $top = [Math]::Min($top, $box.Y)
                    $right = [Math]::Max($right, $box.X + $box.Width)
                    $bottom = [Math]::Max($bottom, $box.Y + $box.Height)
                }
                $text = $line.Text -replace '[\t\r\n]', ' '
                $lines.Add(('{0} {1} {2} {3}' -f [int]$left, [int]$top, [int]$right, [int]$bottom) + "`t" + $text)
            }
            $pageTexts.Add(($lines -join "`n"))
        } finally {
            if ($null -ne $bitmap) { $bitmap.Dispose() }
            if ($null -ne $stream) { $stream.Dispose() }
            $page.Dispose()
        }
    }

    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    [Console]::Write(($pageTexts -join "`f"))
    exit 0
} catch {
    exit 1
}
