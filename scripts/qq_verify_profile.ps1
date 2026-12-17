param([int]$QqProcessId, [long]$ChatWindowId, [long]$ProfileWindowId,
      [string]$ExpectedNameBase64, [string]$ExpectedAccount, [switch]$FocusEditor)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
Add-Type @'
using System;
using System.Runtime.InteropServices;
public static class AcmaQqProfileWindow {
    [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] public static extern bool PostMessage(IntPtr h, uint m, IntPtr w, IntPtr l);
}
'@
$chatHandle = [IntPtr]$ChatWindowId
$cardHandle = [IntPtr]$ProfileWindowId
if ($chatHandle -eq $cardHandle) { throw 'Profile must be a separate window.' }
$main = [Windows.Automation.AutomationElement]::FromHandle($chatHandle)
$card = [Windows.Automation.AutomationElement]::FromHandle($cardHandle)
if ($main.Current.ProcessId -ne $QqProcessId -or $card.Current.ProcessId -ne $QqProcessId -or
    (Get-Process -Id $QqProcessId).ProcessName -ne 'QQ') { throw 'QQ process identity changed.' }
$scope = [Windows.Automation.TreeScope]::Descendants
$any = [Windows.Automation.Condition]::TrueCondition
$profile = @($card.FindAll($scope, $any) | Where-Object { $_.Current.ClassName -eq 'buddy-profile' })
if ($profile.Count -ne 1) { throw 'Expected one verified QQ contact card.' }
try {
    $name = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($ExpectedNameBase64))
    $headers = @($main.FindAll($scope, $any) | Where-Object { $_.Current.ClassName -eq 'chat-header__contact-name' })
    $walker = [Windows.Automation.TreeWalker]::RawViewWalker
    $values = @($profile[0].FindAll($scope, $any) | ForEach-Object {
        $current = $_.Current
        if ($current.ControlType -eq [Windows.Automation.ControlType]::Text -and
            $current.Name -cmatch '^[0-9]{4,20}$') {
            $parent = $walker.GetParent($_)
            if ($parent -and $parent.Current.ClassName -eq 'buddy-profile__header-uid') {
                [string]$current.Name
            }
        }
    })
    $headerMatches = $headers.Count -eq 1 -and $headers[0].Current.Name -ceq $name
    $accountMatches = $values.Count -eq 1 -and $values[0] -ceq $ExpectedAccount
    $matched = $headerMatches -and $accountMatches
} finally {
    $null = [AcmaQqProfileWindow]::PostMessage($cardHandle, 0x0010, [IntPtr]::Zero, [IntPtr]::Zero)
}
for ($i = 0; $i -lt 10 -and [AcmaQqProfileWindow]::IsWindowVisible($cardHandle); $i++) {
    Start-Sleep -Milliseconds 100
}
$closed = -not [AcmaQqProfileWindow]::IsWindowVisible($cardHandle)
$directions = @()
if ($matched -and $closed) {
    $directions = @(foreach ($node in $main.FindAll($scope, $any)) {
        $class = $node.Current.ClassName
        if ($class -notmatch '^msg-content-container.*\bcontainer--(self|others)\b') { continue }
        $outgoing = $Matches[1] -eq 'self'
        $labels = @($node.FindAll($scope, $any) | Where-Object {
            $_.Current.ControlType -eq [Windows.Automation.ControlType]::Text -and $_.Current.Name
        } | ForEach-Object { [string]$_.Current.Name })
        if ($labels.Count -eq 1 -and $labels[0].Length -le 200) {
            @{ text = $labels[0]; outgoing = $outgoing }
        } else {
            @{ text = ''; outgoing = $null }
        }
    }) | Select-Object -Last 20
}
$editor = $null
if ($matched -and $closed) {
    $editors = @($main.FindAll($scope, $any) | Where-Object {
        $_.Current.ClassName -match '(^| )ExEditor-qq-msg-editor( |$)' -and
        $_.Current.IsEnabled -and -not $_.Current.IsOffscreen
    })
    $pattern = $null
    if ($editors.Count -eq 1 -and $editors[0].TryGetCurrentPattern(
            [Windows.Automation.TextPattern]::Pattern, [ref]$pattern)) {
        if ($FocusEditor -and -not $editors[0].Current.HasKeyboardFocus) {
            $editors[0].SetFocus()
            Start-Sleep -Milliseconds 150
        }
        $editor = @{
            token = ($editors[0].GetRuntimeId() -join '.')
            focused = $editors[0].Current.HasKeyboardFocus
            value = $pattern.DocumentRange.GetText(-1)
        }
    }
}
@{ editor = $editor; matched = $matched; header_matches = $headerMatches; account_matches = $accountMatches;
   account_candidates = $values.Count; profile_closed = $closed; directions = @($directions) } |
    ConvertTo-Json -Compress -Depth 4
