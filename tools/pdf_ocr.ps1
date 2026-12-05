param(
  [Parameter(Mandatory=$true)][string]$Path,
  [Parameter(Mandatory=$true)][string]$Out,
  [string]$Lang = ''
)
# 用 Windows 自带的 PDF 渲染 + OCR 把 PDF 转成文本，不需要安装任何第三方库。
# 仅适用于 Windows 10 / 11。

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

Add-Type -AssemblyName System.Runtime.WindowsRuntime

$asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
})[0]
$asTaskAction = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 2 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncAction'
})[0]

function Await($WinRtTask, $ResultType) {
  $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
  $netTask = $asTask.Invoke($null, @($WinRtTask))
  try { $netTask.Wait(-1) | Out-Null } catch { throw $_.Exception.InnerException }
  $netTask.Result
}
function AwaitAction($WinRtAction) {
  $netTask = $asTaskAction.Invoke($null, @($WinRtAction, [System.Threading.CancellationToken]::None))
  try { $netTask.Wait(-1) | Out-Null } catch { throw $_.Exception.InnerException }
}

[Windows.Storage.Streams.InMemoryRandomAccessStream, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataWriter, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Storage.Streams.DataReader, Windows.Storage, ContentType=WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfDocument, Windows.Data.Pdf, ContentType=WindowsRuntime] | Out-Null
[Windows.Data.Pdf.PdfPageRenderOptions, Windows.Data.Pdf, ContentType=WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime] | Out-Null
[Windows.Globalization.Language, Windows.Globalization, ContentType=WindowsRuntime] | Out-Null

# ---- 选 OCR 语言：默认中文，其次日文，最后系统默认
$engine = $null
$candidates = @()
if ($Lang) { $candidates += $Lang }
$candidates += @('zh-Hans-CN', 'ja', 'en-US')
foreach ($tag in $candidates) {
  try {
    $language = New-Object Windows.Globalization.Language $tag
    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromLanguage($language)
  } catch { $engine = $null }
  if ($engine -ne $null) { Write-Host "OCR language: $tag"; break }
}
if ($null -eq $engine) {
  $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
}
if ($null -eq $engine) { throw "系统没有可用的 OCR 语言包" }

# ---- 读入 PDF 字节
$bytes = [System.IO.File]::ReadAllBytes($Path)
$inStream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
$writer = New-Object Windows.Storage.Streams.DataWriter $inStream
$writer.WriteBytes($bytes)
[void](Await ($writer.StoreAsync()) ([uint32]))
[void](Await ($writer.FlushAsync()) ([bool]))
$writer.DetachStream() | Out-Null
$inStream.Seek(0)

$pdf = Await ([Windows.Data.Pdf.PdfDocument]::LoadFromStreamAsync($inStream)) ([Windows.Data.Pdf.PdfDocument])
$total = $pdf.PageCount
Write-Host "pages: $total"

$sb = New-Object System.Text.StringBuilder
for ($i = 0; $i -lt $total; $i++) {
  $page = $pdf.GetPage($i)
  $renderStream = New-Object Windows.Storage.Streams.InMemoryRandomAccessStream
  $options = New-Object Windows.Data.Pdf.PdfPageRenderOptions
  # 放大到约 200 DPI，OCR 更准
  $options.DestinationWidth = [uint32]([math]::Min([double]$page.Size.Width * 2.2, 4000))
  AwaitAction ($page.RenderToStreamAsync($renderStream, $options))
  $renderStream.Seek(0)

  $decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($renderStream)) ([Windows.Graphics.Imaging.BitmapDecoder])
  $bitmap = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap])
  $result = Await ($engine.RecognizeAsync($bitmap)) ([Windows.Media.Ocr.OcrResult])

  [void]$sb.AppendLine("## 第 $($i + 1) 页")
  [void]$sb.AppendLine()
  foreach ($line in $result.Lines) {
    [void]$sb.AppendLine($line.Text)
  }
  [void]$sb.AppendLine()
  $renderStream.Dispose()
  $page.Dispose()
}

[System.IO.File]::WriteAllText($Out, $sb.ToString(), (New-Object System.Text.UTF8Encoding $false))
$inStream.Dispose()
Write-Host "done"
