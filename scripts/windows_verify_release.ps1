# Called by the release-specific double-click entry after it has authenticated these exact bytes.
$ErrorActionPreference = 'Stop'
$root = [IO.Path]::GetFullPath($env:ALPHA_DIR).TrimEnd('\')
$streams = [Collections.Generic.List[IDisposable]]::new()
$sha = [Security.Cryptography.SHA256]::Create()
function Open-ReleaseFile([string]$path) {
    $attrs = [IO.File]::GetAttributes($path)
    if (($attrs -band [IO.FileAttributes]::ReparsePoint) -or ($attrs -band [IO.FileAttributes]::Directory)) {
        throw 'Release contains a link or invalid file.'
    }
    $stream = [IO.File]::Open($path, 'Open', 'Read', 'Read')
    $streams.Add($stream)
    return $stream
}
function Hash-ReleaseFile([IO.Stream]$stream) {
    $stream.Position = 0
    return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','').ToLowerInvariant()
}
try {
    for ($parent = [IO.DirectoryInfo]::new($root); $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked release path.' }
    }
    $disk = '\\?\' + $root
    $manifest = Open-ReleaseFile ([IO.Path]::Combine($disk, 'WINDOWS-MANIFEST.json'))
    if ($manifest.Length -gt 10000000 -or (Hash-ReleaseFile $manifest) -ne $env:ALPHA_MANIFEST) {
        throw 'Release manifest integrity check failed.'
    }
    $manifest.Position = 0
    $reader = [IO.StreamReader]::new($manifest,[Text.Encoding]::UTF8,$false,4096,$true)
    try { $json = $reader.ReadToEnd() } finally { $reader.Dispose() }
    Add-Type -AssemblyName System.Web.Extensions
    $parser = [Web.Script.Serialization.JavaScriptSerializer]::new()
    $parser.MaxJsonLength = 10000000
    $files = $parser.DeserializeObject($json)
    $pending = [Collections.Generic.Stack[string]]::new()
    $pending.Push($disk)
    $count = 0
    $launcher = [string]([char]0x6253)+[char]0x5f00+[char]0x5de5+[char]0x4f5c+[char]0x53f0+'.cmd'
    while ($pending.Count) {
        $folder = $pending.Pop()
        foreach ($path in [IO.Directory]::EnumerateFileSystemEntries($folder)) {
            $attr = [IO.File]::GetAttributes($path)
            if ($attr -band [IO.FileAttributes]::ReparsePoint) { throw 'Release contains a link.' }
            if ($attr -band [IO.FileAttributes]::Directory) { $pending.Push($path); continue }
            $name = $path.Substring($disk.Length + 1).Replace('\','/')
            if ($name -ceq 'WINDOWS-MANIFEST.json') { continue }
            if ($name -ceq $launcher) { $null = Open-ReleaseFile $path; continue }
            if (-not $files.ContainsKey($name)) { throw ('Unexpected release file: ' + $name) }
            if ((Hash-ReleaseFile (Open-ReleaseFile $path)) -cne $files[$name]) { throw ('Changed release file: ' + $name) }
            $count++
        }
    }
    if ($count -ne $files.Count) { throw 'Release files are missing.' }
    [Environment]::SetEnvironmentVariable('PYTHONPATH',$null,'Process')
    [Environment]::SetEnvironmentVariable('PYTHONHOME',$null,'Process')
    [Environment]::SetEnvironmentVariable('NODE_OPTIONS',$null,'Process')
    [Environment]::SetEnvironmentVariable('NODE_PATH',$null,'Process')
    $env:PATH = [IO.Path]::Combine($env:SystemRoot, 'System32')
    $interpreter = [IO.Path]::Combine($root,'workspace-operator','runtime','python.exe')
    Push-Location -LiteralPath $root
    try {
        if ($env:ALPHA_CHECK) { & $interpreter -I -B -X utf8 -m scripts.launch_workspace_windows --check-bundle }
        else { & $interpreter -I -B -X utf8 -m scripts.launch_workspace_windows }
        $code = $LASTEXITCODE
    } finally { Pop-Location }
} finally {
    foreach ($stream in $streams) { $stream.Dispose() }
    $sha.Dispose()
}
exit $code
