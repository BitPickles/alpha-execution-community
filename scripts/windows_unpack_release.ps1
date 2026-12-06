# The outer entry authenticates this script. Hold the exact payload bytes while verifying and unpacking.
$ErrorActionPreference = 'Stop'
$source = [IO.Path]::GetFullPath($env:ALPHA_DIR)
$rev = $env:ALPHA_REVISION
if ($rev -cnotmatch '^[0-9a-f]{40}$' -or $env:ALPHA_PAYLOAD -cnotmatch '^[0-9a-f]{64}$') {
    throw 'Invalid release identity.'
}
$stream = [IO.File]::Open(('\\?\'+[IO.Path]::Combine($source,'workbench.zip')), 'Open', 'Read', 'Read')
$sha = [Security.Cryptography.SHA256]::Create()
$archive = $null
$guard = $null
$locked = $false
$stage = $null
try {
    $h = [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-','').ToLowerInvariant()
    if ($h -cne $env:ALPHA_PAYLOAD) { throw 'The downloaded workbench is incomplete. Download or extract it again.' }
    $base = [IO.Path]::Combine([Environment]::GetFolderPath('LocalApplicationData'),'AlphaExecutionCommunity','wb')
    if ($env:ALPHA_CHECK) { $base = [IO.Path]::Combine([IO.Path]::GetTempPath(),'alpha-workbench-checks') }
    $base = [IO.Path]::GetFullPath($base)
    if ($base -notmatch '^[A-Za-z]:\\') { throw 'A local Windows release directory is required.' }
    $null = [IO.Directory]::CreateDirectory($base)
    for ($parent = [IO.DirectoryInfo]::new($base); $null -ne $parent; $parent = $parent.Parent) {
        if ($parent.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw 'The release location contains a link.' }
    }
    $guard = [Threading.Mutex]::new($false, 'Local\AlphaExecutionCommunity.Unpack.'+$rev)
    try { $locked = $guard.WaitOne(180000) } catch [Threading.AbandonedMutexException] { $locked=$true }
    if (!$locked) { throw 'Another window is still unpacking this workbench.' }
    $target = [IO.Path]::Combine($base,$rev)
    if (![IO.Directory]::Exists($target)) {
        $stage = [IO.Path]::Combine($base,('.extract-'+[Guid]::NewGuid().ToString('N')))
        $null = [IO.Directory]::CreateDirectory($stage)
        $disk = '\\?\'+$stage
        Add-Type -AssemblyName System.IO.Compression
        $stream.Position = 0
        $archive = [IO.Compression.ZipArchive]::new($stream,[IO.Compression.ZipArchiveMode]::Read,$true)
        if ($archive.Entries.Count -gt 50000) { throw 'Invalid release file count.' }
        $prefix = $rev+'/'
        foreach ($item in $archive.Entries) {
            $name = $item.FullName
            if (!$name.StartsWith($prefix,[StringComparison]::Ordinal) -or $name.EndsWith('/')) { throw 'Invalid release path.' }
            $name = $name.Substring($prefix.Length)
            if (!$name -or $name.Contains('\') -or $name -match '[:*?"<>|\x00-\x1f]') { throw 'Invalid release filename.' }
            foreach ($part in $name.Split('/')) {
                if (!$part -or $part.EndsWith('.') -or $part.EndsWith(' ') -or
                    $part -match '^(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(\.|$)') { throw 'Invalid Windows release filename.' }
            }
            $file = [IO.Path]::Combine($disk,$name.Replace('/','\'))
            $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($file))
            $inputFile = $item.Open()
            try {
                $dest = [IO.File]::Open($file,'CreateNew','Write','None')
                try { $inputFile.CopyTo($dest) } finally { $dest.Dispose() }
            } finally { $inputFile.Dispose() }
        }
        $archive.Dispose(); $archive = $null
        [IO.Directory]::Move($stage,$target)
        $stage = $null
    }
    if ([IO.Directory]::GetParent($target).FullName -ne $base -or
        ([IO.File]::GetAttributes($target) -band [IO.FileAttributes]::ReparsePoint)) { throw 'Invalid unpacked release location.' }
    # Reuse only the exact inner launcher from this download. It authenticates all unpacked files.
    $entry = [string]([char]0x6253)+[char]0x5f00+[char]0x5de5+[char]0x4f5c+[char]0x53f0+'.cmd'
    $entryPath = [IO.Path]::Combine($target,$entry)
    if ([IO.File]::GetAttributes($entryPath) -band [IO.FileAttributes]::ReparsePoint) { throw 'Linked launcher.' }
    $held = [IO.File]::Open($entryPath,'Open','Read','Read')
    try {
        if ([BitConverter]::ToString($sha.ComputeHash($held)).Replace('-','') -ne $env:ALPHA_INNER) {
            throw 'The existing workbench launcher belongs to another release.'
        }
        if ($env:ALPHA_CHECK) { & $entryPath '--check-bundle' } else { & $entryPath }
        $code=$LASTEXITCODE
    } finally { $held.Dispose() }
} finally {
    if ($null -ne $archive) { $archive.Dispose() }
    $stream.Dispose(); $sha.Dispose()
    if ($locked) { $guard.ReleaseMutex() }
    if ($null -ne $guard) { $guard.Dispose() }
    # On failure retain the unpublished staging directory. Never delete an existing release or user data.
}
exit $code
