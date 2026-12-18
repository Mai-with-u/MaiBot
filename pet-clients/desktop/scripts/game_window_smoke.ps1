param(
    [Int64] $PetHwnd,
    [Int32] $PetProcessId,
    [Parameter(Mandatory = $true, ParameterSetName = 'Point')]
    [Int32] $X,
    [Parameter(Mandatory = $true, ParameterSetName = 'Point')]
    [Int32] $Y,
    [Parameter(Mandatory = $true, ParameterSetName = 'Game')]
    [string] $GameDirectory,
    [int] $ViewportWidth,
    [int] $ViewportHeight,
    [Int64] $TargetHwnd,
    [Int32] $TargetProcessId,
    [switch] $Click,
    [string] $CapturePath
)

if (-not $PetHwnd -and -not $PetProcessId) {
    throw 'Provide -PetHwnd or -PetProcessId.'
}
if ($PetHwnd -and $PetProcessId) {
    throw 'Provide only one of -PetHwnd and -PetProcessId.'
}

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
Add-Type -ReferencedAssemblies System.Drawing -TypeDefinition @'
using System;
using System.Collections.Generic;
using System.Drawing;
using System.Runtime.InteropServices;

public static class DesktopPetNativeSmoke {
    [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X; public int Y; }
    [StructLayout(LayoutKind.Sequential)] public struct RECT { public int Left; public int Top; public int Right; public int Bottom; }
    public delegate bool EnumWindowsProc(IntPtr hwnd, IntPtr data);

    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(POINT point);
    [DllImport("user32.dll", EntryPoint = "GetWindowLongPtrW")] public static extern IntPtr GetWindowLongPtr(IntPtr hwnd, int index);
    [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr hwnd, out RECT rect);
    [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr hwnd, out RECT rect);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
    [DllImport("user32.dll")] public static extern bool EnumWindows(EnumWindowsProc callback, IntPtr data);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern void mouse_event(uint flags, uint dx, uint dy, int data, UIntPtr extraInfo);
    [DllImport("user32.dll")] public static extern void keybd_event(byte vk, byte scan, uint flags, UIntPtr extra);
    [DllImport("user32.dll")] public static extern uint MapVirtualKey(uint key, uint kind);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr hwnd, System.Text.StringBuilder text, int size);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr hwnd, uint flags);
    [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr hwnd, ref POINT pt);
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr hwnd, int command);
    [DllImport("user32.dll")] public static extern bool BringWindowToTop(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr SetFocus(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern IntPtr SetActiveWindow(IntPtr hwnd);
    [DllImport("user32.dll")] public static extern bool AttachThreadInput(uint attach, uint attachTo, bool attachState);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr hwnd, IntPtr processId);
    [DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
    [DllImport("user32.dll")] public static extern bool SetWindowPos(IntPtr hwnd, IntPtr insertAfter, int x, int y, int cx, int cy, uint flags);

    public static bool ForceForeground(IntPtr hwnd) {
        const uint SWP_NOSIZE=1, SWP_NOMOVE=2, SWP_SHOWWINDOW=0x40;
        IntPtr fg=GetForegroundWindow();
        uint from=GetWindowThreadProcessId(fg,IntPtr.Zero), to=GetWindowThreadProcessId(hwnd,IntPtr.Zero);
        if (from != to) AttachThreadInput(from,to,true);
        ShowWindow(hwnd,5); BringWindowToTop(hwnd); SetActiveWindow(hwnd); SetFocus(hwnd);
        bool ok=SetForegroundWindow(hwnd);
        SetWindowPos(hwnd,new IntPtr(-1),0,0,0,0,SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW);
        SetWindowPos(hwnd,new IntPtr(-2),0,0,0,0,SWP_NOMOVE|SWP_NOSIZE|SWP_SHOWWINDOW);
        if (from != to) AttachThreadInput(from,to,false);
        return ok && GetForegroundWindow()==hwnd;
    }

    public static int[] Sample(Rectangle rect) {
        int[] counts = new int[4];
        Color[] colors = {Color.FromArgb(236,147,65),Color.FromArgb(255,248,236),
                          Color.FromArgb(29,29,27),Color.FromArgb(19,101,139)};
        using (Bitmap shot = Capture(rect))
            for (int y=0;y<shot.Height;y++) for(int x=0;x<shot.Width;x++) {
                Color p=shot.GetPixel(x,y);
                for(int i=0;i<colors.Length;i++) {
                    Color c=colors[i];
                    if(Math.Abs(p.R-c.R)<=12 && Math.Abs(p.G-c.G)<=12 && Math.Abs(p.B-c.B)<=12) counts[i]++;
                }
            }
        return counts;
    }

    public static List<IntPtr> VisibleWindowsForProcess(int processId) {
        var result = new List<IntPtr>();
        EnumWindows((hwnd, data) => {
            uint pid;
            GetWindowThreadProcessId(hwnd, out pid);
            if (pid == processId && IsWindowVisible(hwnd)) result.Add(hwnd);
            return true;
        }, IntPtr.Zero);
        return result;
    }

    public static Bitmap Capture(Rectangle rectangle) {
        var bitmap = new Bitmap(Math.Max(1, rectangle.Width), Math.Max(1, rectangle.Height));
        using (var graphics = Graphics.FromImage(bitmap)) {
            graphics.CopyFromScreen(rectangle.Left, rectangle.Top, 0, 0, bitmap.Size);
        }
        return bitmap;
    }
}
'@

function Get-WindowProcessId([IntPtr] $Hwnd) {
    [uint32] $processId = 0
    [void][DesktopPetNativeSmoke]::GetWindowThreadProcessId($Hwnd, [ref] $processId)
    return [int]$processId
}

if ($GameDirectory) {
    Add-Type -AssemblyName System.Windows.Forms
    [void][DesktopPetNativeSmoke]::SetThreadDpiAwarenessContext([IntPtr]::new(-4))
    $windows = @([DesktopPetNativeSmoke]::VisibleWindowsForProcess($PetProcessId) | Where-Object {
        $r = [DesktopPetNativeSmoke+RECT]::new()
        [DesktopPetNativeSmoke]::GetClientRect($_,[ref]$r) -and
            [Math]::Abs($r.Right-$ViewportWidth) -le 1 -and [Math]::Abs($r.Bottom-$ViewportHeight) -le 1
    })
    if ($windows.Count -ne 1) { throw "Expected one visible pet HWND matching ${ViewportWidth}x${ViewportHeight}, got $($windows.Count)" }
    $pet = $windows[0]
    $form = New-Object Windows.Forms.Form
    $form.FormBorderStyle = 'None'
    $form.StartPosition = 'Manual'
    $form.Bounds = [Windows.Forms.Screen]::FromHandle($pet).Bounds
    $form.BackColor = [Drawing.Color]::FromArgb(19,101,139)
    $form.Text = 'MaiBot borderless smoke target'
    $mouse = @{Left=0; Right=0; Wheel=0; LostFocus=0}
    $probe = @{point=[Drawing.Point]::Empty; observed=[Collections.ArrayList]::new()}
    $form.add_MouseDown({param($s,$e)
        [void]$probe.observed.Add("$($e.Button)@$($e.X),$($e.Y)")
        if ($e.Location.Equals($probe.point)) { $mouse[$e.Button.ToString()]++ }
    })
    $form.add_MouseWheel({param($s,$e)
        [void]$probe.observed.Add("wheel@$($e.X),$($e.Y)")
        if ($e.Location.Equals($probe.point)) { $mouse.Wheel += $e.Delta }
    })
    $form.add_Deactivate({$mouse.LostFocus++})
    function Pump([int]$ms) {
        $clock = [Diagnostics.Stopwatch]::StartNew()
        do { [Windows.Forms.Application]::DoEvents(); Start-Sleep -Milliseconds 5 } while ($clock.ElapsedMilliseconds -lt $ms)
    }
    function Focused { [DesktopPetNativeSmoke]::GetForegroundWindow() -eq $form.Handle }
    function ScreenRect($box) {
        $origin = [DesktopPetNativeSmoke+POINT]::new()
        if (![DesktopPetNativeSmoke]::ClientToScreen($pet,[ref]$origin)) { throw 'Lost pet HWND' }
        $r = [Drawing.Rectangle]::new($origin.X+$box.x,$origin.Y+$box.y,$box.w,$box.h)
        if (!$form.Bounds.Contains($r)) { throw "Probe outside target: $r in $($form.Bounds)" }
        return $r
    }
    function Hit($rect) {
        $pt = [DesktopPetNativeSmoke+POINT]::new()
        $pt.X = $rect.X + [int]($rect.Width/2); $pt.Y = $rect.Y + [int]($rect.Height/2)
        return [DesktopPetNativeSmoke]::GetAncestor([DesktopPetNativeSmoke]::WindowFromPoint($pt),2)
    }
    function Chord($cmd) {
        if ($cmd.petInput) {
            if ([DesktopPetNativeSmoke]::GetForegroundWindow() -ne $pet) { throw 'Pet must own keyboard focus' }
        } elseif ($cmd.settingsTitle) {
            $hwnd = [DesktopPetNativeSmoke]::GetForegroundWindow()
            $title = [Text.StringBuilder]::new(256)
            [void][DesktopPetNativeSmoke]::GetWindowText($hwnd,$title,$title.Capacity)
            if ((Get-WindowProcessId $hwnd) -ne $PetProcessId -or $title.ToString() -ne $cmd.settingsTitle) {
                throw 'Settings HWND must be foreground before recording or closing'
            }
        } elseif (!(Focused)) { throw 'Game not foreground before hotkey' }
        [byte[]]$keys = if ($cmd.keys) { $cmd.keys } else { 0xa2,0xa4,0x47 }
        foreach ($flags in 0,2) {
            if ($flags) { [array]::Reverse($keys) }
            foreach ($k in $keys) {
                [DesktopPetNativeSmoke]::keybd_event($k,[DesktopPetNativeSmoke]::MapVirtualKey($k,0),$flags,[UIntPtr]::Zero)
            }
        }
        Pump 150
    }
    $oldCursor = [Windows.Forms.Cursor]::Position
    try {
        $form.TopMost = $true
        $form.Show()
        $form.Activate()
        [void][DesktopPetNativeSmoke]::ForceForeground($form.Handle)
        Pump 200
        if (!(Focused)) {
            $center = $form.RectangleToScreen($form.ClientRectangle)
            if ((Hit $center) -ne $form.Handle) { throw "Game not exposed at center: rect=$center hit=$(Hit $center) game=$($form.Handle) fg=$([DesktopPetNativeSmoke]::GetForegroundWindow())" }
            [void][DesktopPetNativeSmoke]::SetCursorPos($center.X+$center.Width/2,$center.Y+$center.Height/2)
            [DesktopPetNativeSmoke]::mouse_event(6,0,0,0,[UIntPtr]::Zero)
            Pump 150
        }
        $form.TopMost = $false
        Pump 150
        if (!(Focused) -or $form.RectangleToScreen($form.ClientRectangle) -ne [Windows.Forms.Screen]::FromHandle($pet).Bounds) {
            throw 'Could not establish foreground fullscreen borderless target'
        }
        $mouse.Left=0; $mouse.LostFocus=0
        [Console]::WriteLine('READY')
        $request = Join-Path $GameDirectory 'command.json'
        $clock = [Diagnostics.Stopwatch]::StartNew()
        while ($clock.Elapsed.TotalSeconds -lt 90) {
            Pump 15
            if (![IO.File]::Exists($request)) { continue }
            $cmd = [IO.File]::ReadAllText($request) | ConvertFrom-Json
            [IO.File]::Delete($request)
            if ($cmd.op -eq 'quit') { break }
            if ($cmd.op -eq 'dragPanel') {
                $body = ScreenRect $cmd.body
                if ((Hit $body) -ne $pet) { throw 'Pet must own drag start' }
                $work = [Windows.Forms.Screen]::FromHandle($pet).WorkingArea
                $x = $body.X + $body.Width / 2
                $y = $body.Y + $body.Height / 2
                [void][DesktopPetNativeSmoke]::SetCursorPos($x,$y)
                Pump 50
                [DesktopPetNativeSmoke]::mouse_event(2,0,0,0,[UIntPtr]::Zero)
                try {
                    Pump 60
                    $moves = 0
                    $rect = [DesktopPetNativeSmoke+RECT]::new()
                    [void][DesktopPetNativeSmoke]::GetWindowRect($pet,[ref]$rect)
                    if ($cmd.hideKey) {
                        $left = $rect.Left
                        [void][DesktopPetNativeSmoke]::SetCursorPos(($x + $work.Left + $work.Width / 2) / 2,$y)
                        for ($i=0; $i -lt 20 -and $rect.Left -eq $left; $i++) {
                            Pump 10
                            [void][DesktopPetNativeSmoke]::GetWindowRect($pet,[ref]$rect)
                        }
                        if ($rect.Left -eq $left) { throw 'Pet did not move before hide' }
                        Chord @{keys=@($cmd.hideKey); petInput=$true}
                    } else {
                        for ($i=1; $i -le 48; $i++) {
                            [void][DesktopPetNativeSmoke]::SetCursorPos(
                                $x + ($work.Left + $body.Width * .6 - $x) * $i / 48,
                                $y + ($work.Top + $body.Height * .8 - $y) * $i / 48)
                            Pump 10
                            $left = $rect.Left
                            [void][DesktopPetNativeSmoke]::GetWindowRect($pet,[ref]$rect)
                            if ($rect.Left -ne $left) { $moves++ }
                        }
                    }
                } finally { [DesktopPetNativeSmoke]::mouse_event(4,0,0,0,[UIntPtr]::Zero) }
                Pump 150
            }
            if ($cmd.op -eq 'chord') { Chord $cmd }
            if ($cmd.op -eq 'focusGame') { [void][DesktopPetNativeSmoke]::ForceForeground($form.Handle); Pump 150 }
            $result = @{focused=(Focused); game=$form.Handle.ToInt64(); pet=$pet.ToInt64();
                petVisible=[DesktopPetNativeSmoke]::IsWindowVisible($pet);
                exStyle=('0x{0:X}' -f [DesktopPetNativeSmoke]::GetWindowLongPtr($pet,-20).ToInt64())}
            if ($cmd.op -eq 'dragPanel') { $result.moves = $moves }
            if ($cmd.op -eq 'windows') {
                $fg = [DesktopPetNativeSmoke]::GetForegroundWindow()
                $result.foregroundProcess=(Get-Process -Id (Get-WindowProcessId $fg)).ProcessName
                $result.windows = @([DesktopPetNativeSmoke]::VisibleWindowsForProcess($PetProcessId) | ForEach-Object {
                    $title = [Text.StringBuilder]::new(256)
                    [void][DesktopPetNativeSmoke]::GetWindowText($_,$title,$title.Capacity)
                    $title.ToString()
                })
            }
            foreach ($name in 'control','body','speech') {
                if ($name -eq 'control' -and $cmd.op -eq 'control') {
                    $rect = @(foreach ($fraction in 0.5,0.25,0.75) {
                        $test = $form.RectangleToScreen([Drawing.Rectangle]::new([int]($form.ClientSize.Width*$fraction),
                            [int]($form.ClientSize.Height/2),16,16))
                        if ((Hit $test) -eq $form.Handle) { $test; break }
                    })[0]
                    if (!$rect) {
                        $other = Hit $test
                        $process = Get-Process -Id (Get-WindowProcessId $other)
                        throw "No exposed game control point: covering process=$($process.ProcessName) HWND=$other foreground=$([DesktopPetNativeSmoke]::GetForegroundWindow()) game=$($form.Handle)"
                    }
                } elseif ($cmd.$name) { $rect = ScreenRect $cmd.$name } else { continue }
                $result[$name] = @{pixels=[DesktopPetNativeSmoke]::Sample($rect); hit=(Hit $rect).ToInt64()}
                if ($cmd.op -in 'control','input') {
                    foreach ($key in 'Left','Right','Wheel') { $mouse[$key]=0 }
                    $x=$rect.X+[int]($rect.Width/2); $y=$rect.Y+[int]($rect.Height/2)
                    $probe.point=$form.PointToClient([Drawing.Point]::new($x,$y))
                    $probe.observed.Clear()
                    if ((Hit $rect) -notin $form.Handle,$pet) { throw 'Refusing to inject over unrelated window' }
                    if (![DesktopPetNativeSmoke]::SetCursorPos($x,$y)) { throw 'Could not position pointer' }
                    $result[$name].point="$($probe.point.X),$($probe.point.Y)"
                    [DesktopPetNativeSmoke]::mouse_event(2048,0,0,120,[UIntPtr]::Zero)
                    foreach ($down in 2,8) {
                        if ((Hit $rect) -notin $form.Handle,$pet) { throw 'Probe point no longer owned by fixture' }
                        [DesktopPetNativeSmoke]::mouse_event($down,0,0,0,[UIntPtr]::Zero)
                        try {
                            if ((Hit $rect) -notin $form.Handle,$pet) { throw 'Probe point no longer owned by fixture' }
                        } finally {
                            [DesktopPetNativeSmoke]::mouse_event(($down -shl 1),0,0,0,[UIntPtr]::Zero)
                        }
                    }
                    Pump 100
                    $result[$name].cursor=[Windows.Forms.Cursor]::Position.ToString()
                    $result[$name].observed=$probe.observed.ToArray()
                    $result[$name].received=@($mouse.Left,$mouse.Right,$mouse.Wheel)
                }
            }
            $result.events=$mouse; $result.focused=(Focused)
            [Console]::WriteLine(($result | ConvertTo-Json -Compress -Depth 4))
        }
    } finally { $form.Dispose(); [Windows.Forms.Cursor]::Position = $oldCursor }
    return
}

if ($PetProcessId) {
    $windows = [DesktopPetNativeSmoke]::VisibleWindowsForProcess($PetProcessId)
    if ($windows.Count -ne 1) {
        throw "Expected exactly one visible window for pet process $PetProcessId; found $($windows.Count). Use -PetHwnd."
    }
    $pet = $windows[0]
} else {
    $pet = [IntPtr]::new($PetHwnd)
}

$point = [DesktopPetNativeSmoke+POINT]::new()
$point.X = $X
$point.Y = $Y
$hit = [DesktopPetNativeSmoke]::WindowFromPoint($point)
$style = [DesktopPetNativeSmoke]::GetWindowLongPtr($pet, -20).ToInt64()
$passThrough = (($style -band 0x20) -ne 0)
$petProcess = Get-WindowProcessId $pet
$hitProcess = Get-WindowProcessId $hit

$rect = [DesktopPetNativeSmoke+RECT]::new()
if (-not [DesktopPetNativeSmoke]::GetWindowRect($pet, [ref] $rect)) {
    throw "GetWindowRect failed for pet HWND $pet."
}

Write-Host ("pet hwnd={0} process={1} bounds=({2},{3})-({4},{5})" -f $pet, $petProcess, $rect.Left, $rect.Top, $rect.Right, $rect.Bottom)
Write-Host ("point=({0},{1}) WindowFromPoint={2} process={3} WS_EX_TRANSPARENT={4}" -f $X, $Y, $hit, $hitProcess, $passThrough)

if (-not $passThrough) {
    throw 'The pet HWND does not have WS_EX_TRANSPARENT; apply game mode before running this smoke.'
}
if ($hit -eq $pet) {
    throw 'WindowFromPoint still resolves to the pet HWND.'
}
if ($TargetHwnd -and $hit -ne [IntPtr]::new($TargetHwnd)) {
    throw "WindowFromPoint resolved to $hit, expected target HWND $TargetHwnd."
}
if ($TargetProcessId -and $hitProcess -ne $TargetProcessId) {
    throw "WindowFromPoint resolved to process $hitProcess, expected target process $TargetProcessId."
}

if ($CapturePath) {
    $capture = [DesktopPetNativeSmoke]::Capture([Drawing.Rectangle]::new(
        $rect.Left, $rect.Top, $rect.Right - $rect.Left, $rect.Bottom - $rect.Top))
    try { $capture.Save((Resolve-Path (Split-Path -Parent $CapturePath)).Path + '\' + (Split-Path -Leaf $CapturePath)) }
    finally { $capture.Dispose() }
    Write-Host "captured pet bounds to $CapturePath"
}

if ($Click) {
    $before = [DesktopPetNativeSmoke]::GetForegroundWindow()
    [void][DesktopPetNativeSmoke]::SetCursorPos($X, $Y)
    [DesktopPetNativeSmoke]::mouse_event(0x0002, 0, 0, 0, [UIntPtr]::Zero)
    [DesktopPetNativeSmoke]::mouse_event(0x0004, 0, 0, 0, [UIntPtr]::Zero)
    $after = [DesktopPetNativeSmoke]::GetForegroundWindow()
    Write-Host "foreground before=$before after=$after"
    if ($TargetHwnd -and $after -ne [IntPtr]::new($TargetHwnd)) {
        throw "Click changed foreground window to $after, expected target HWND $TargetHwnd."
    }
    if ($TargetProcessId -and (Get-WindowProcessId $after) -ne $TargetProcessId) {
        throw "Click changed foreground process to $(Get-WindowProcessId $after), expected $TargetProcessId."
    }
}
