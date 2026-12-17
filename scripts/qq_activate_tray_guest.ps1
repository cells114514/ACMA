param([Parameter(Mandatory = $true)][int]$QqProcessId,
      [Parameter(Mandatory = $true)][long]$QqWindowId)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes, Accessibility
Add-Type -ReferencedAssemblies Accessibility -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using Accessibility;

public static class AcmaQqNotifyArea {
    [DllImport("oleacc.dll")]
    static extern int AccessibleObjectFromWindow(IntPtr window, uint objectId, ref Guid iid,
        [MarshalAs(UnmanagedType.Interface)] out IAccessible result);
    [DllImport("oleacc.dll")]
    static extern int AccessibleChildren(IAccessible parent, int start, int count,
        [Out, MarshalAs(UnmanagedType.LPArray, SizeParamIndex = 2)] object[] items, out int read);
    [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr window, uint msg, IntPtr w, IntPtr l);

    public static int Activate(IntPtr toolbar, bool allowUnlabeled) {
        IAccessible root;
        Guid iid = typeof(IAccessible).GUID;
        Marshal.ThrowExceptionForHR(AccessibleObjectFromWindow(toolbar, unchecked((uint)-4), ref iid, out root));
        var children = new object[root.accChildCount];
        int read;
        Marshal.ThrowExceptionForHR(AccessibleChildren(root, 0, children.Length, children, out read));
        IAccessible target = null;
        object targetId = null;
        int matches = 0;
        for (int i = 0; i < read; i++) {
            var child = children[i] as IAccessible;
            var parent = child ?? root;
            object id = child == null ? children[i] : 0;
            string name = parent.get_accName(id) ?? "";
            bool matchesName = name.IndexOf("QQ", StringComparison.OrdinalIgnoreCase) >= 0;
            bool matchesBinding = allowUnlabeled && read == 1 && String.IsNullOrWhiteSpace(name);
            if ((!matchesName && !matchesBinding) ||
                Convert.ToInt32(parent.get_accRole(id)) != 43 ||
                String.IsNullOrEmpty(parent.get_accDefaultAction(id))) continue;
            target = parent;
            targetId = id;
            matches++;
        }
        if (matches == 1) target.accDoDefaultAction(targetId);
        return matches;
    }
}
'@

$main = [IntPtr]$QqWindowId
$owner = [uint32]0
$null = [AcmaQqNotifyArea]::GetWindowThreadProcessId($main, [ref]$owner)
if ($owner -ne $QqProcessId) { throw 'Configured QQ window owner changed.' }
$qq = Get-Process -Id $owner
if ($qq.ProcessName -ne 'QQ' -or $qq.SessionId -ne (Get-Process -Id $PID).SessionId) {
    throw 'Configured window is outside the interactive QQ process.'
}

$root = [Windows.Automation.AutomationElement]::RootElement
$children = [Windows.Automation.TreeScope]::Children
$descendants = [Windows.Automation.TreeScope]::Descendants
$any = [Windows.Automation.Condition]::TrueCondition
$taskbar = @($root.FindAll($children, $any) | Where-Object { $_.Current.ClassName -eq 'Shell_TrayWnd' })
if ($taskbar.Count -ne 1 -or (Get-Process -Id $taskbar[0].Current.ProcessId).ProcessName -ne 'explorer') {
    throw 'Could not uniquely identify the Explorer taskbar.'
}
$explorerId = $taskbar[0].Current.ProcessId
$controls = $taskbar[0].FindAll($descendants, $any)
$visible = @($controls | Where-Object {
    $_.Current.ClassName -eq 'ToolbarWindow32' -and $_.Current.AutomationId -eq '1504'
})
if ($visible.Count -gt 1) { throw 'Notification toolbar is ambiguous.' }
$count = 0
if ($visible.Count -eq 1) { $count = [AcmaQqNotifyArea]::Activate([IntPtr]$visible[0].Current.NativeWindowHandle, $false) }
if ($count -gt 1) { throw 'QQ notification icon is ambiguous.' }

function Get-VisibleOverflowToolbar {
    foreach ($panel in $root.FindAll($children, $any)) {
        $info = $panel.Current
        if ($info.ClassName -ne 'NotifyIconOverflowWindow' -or $info.ProcessId -ne $explorerId -or
            -not [AcmaQqNotifyArea]::IsWindowVisible([IntPtr]$info.NativeWindowHandle)) { continue }
        foreach ($item in $panel.FindAll($descendants, $any)) {
            if ($item.Current.ClassName -eq 'ToolbarWindow32') { [IntPtr]$item.Current.NativeWindowHandle }
        }
    }
}

if ($count -eq 0) {
    $bars = @(Get-VisibleOverflowToolbar)
    if ($bars.Count -eq 0) {
        $button = @($controls | Where-Object {
            $_.Current.ClassName -eq 'Button' -and $_.Current.AutomationId -eq '1502'
        })
        if ($button.Count -ne 1 -or -not [AcmaQqNotifyArea]::PostMessage(
            [IntPtr]$button[0].Current.NativeWindowHandle, 0x00F5, [IntPtr]::Zero, [IntPtr]::Zero)) {
            throw 'Cannot open the notification overflow.'
        }
        for ($i = 0; $i -lt 10 -and $bars.Count -eq 0; $i++) {
            Start-Sleep -Milliseconds 150
            $bars = @(Get-VisibleOverflowToolbar)
        }
    }
    if ($bars.Count -ne 1) {
        throw "Expected one visible notification overflow toolbar, found $($bars.Count)."
    }
    $bound = $false
    $bindingFile = Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal\tray-icon-binding.json'
    if (Test-Path -LiteralPath $bindingFile) {
        $binding = Get-Content -LiteralPath $bindingFile -Raw | ConvertFrom-Json
        $explorerStart = (Get-Process -Id $explorerId).StartTime.ToUniversalTime().Ticks
        $bound = $binding.toolbar -eq [long]$bars[0] -and $binding.explorer -eq $explorerId -and
                 [string]$binding.explorer_start -eq [string]$explorerStart -and
                 $binding.qq_pid -eq $QqProcessId -and $binding.qq_window -eq $QqWindowId
    }
    $count = [AcmaQqNotifyArea]::Activate($bars[0], $bound)
    if ($count -ne 1) {
        throw "Expected one matching QQ notification icon, found $count."
    }
}
for ($i = 0; $i -lt 20; $i++) {
    if ([AcmaQqNotifyArea]::IsWindowVisible($main) -and
        [AcmaQqNotifyArea]::GetForegroundWindow() -eq $main) { return }
    Start-Sleep -Milliseconds 150
}
throw 'The original QQ window was not restored to the foreground.'
