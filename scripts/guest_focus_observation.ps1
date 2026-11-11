# Fixed read-only probe, executed by the existing interactive guest command queue.
# Target assignments are prepended by the controller after policy validation.
$ErrorActionPreference='Stop'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class AcmaFocusRead {
 [StructLayout(LayoutKind.Sequential)] public struct Rect {public int l,t,r,b;}
 [StructLayout(LayoutKind.Sequential)] public struct Gui {public int size,flags;public IntPtr active,focus,capture,menu,move,caret;public Rect rect;}
 [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
 [DllImport("kernel32.dll")] public static extern IntPtr GetConsoleWindow();
 [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h,out uint pid);
 [DllImport("user32.dll")] public static extern bool GetGUIThreadInfo(uint thread,ref Gui info);
 [DllImport("user32.dll")] public static extern bool IsChild(IntPtr parent,IntPtr child);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern IntPtr SendMessageTimeout(IntPtr h,uint m,IntPtr w,IntPtr l,uint flags,uint ms,out IntPtr result);
 public static int[] EditSelection(IntPtr h) {
  IntPtr a=Marshal.AllocHGlobal(4),b=Marshal.AllocHGlobal(4),result;
  try {Marshal.WriteInt32(a,-1);Marshal.WriteInt32(b,-1);
   if(SendMessageTimeout(h,0xB0,a,b,2,300,out result)==IntPtr.Zero)return null;
   return new int[]{Marshal.ReadInt32(a),Marshal.ReadInt32(b)};
  }finally {Marshal.FreeHGlobal(a);Marshal.FreeHGlobal(b);}
 }
}
'@
$unknown=@{status='unknown';reason='not exposed or inaccessible'}
$result=@{window_foreground=$unknown.Clone();control_focus=$unknown.Clone();selection=$unknown.Clone();source='guest Win32/UIAutomation read-only';observed_at=[DateTimeOffset]::Now.ToString('o')}
$target=[IntPtr][long]$targetWindowId
[uint32]$actualTargetPid=0
[void][AcmaFocusRead]::GetWindowThreadProcessId($target,[ref]$actualTargetPid)
if($actualTargetPid -ne $targetProcessId){throw 'Target window identity changed'}
$fg=[AcmaFocusRead]::GetForegroundWindow()
[uint32]$fgProcess=0
[void][AcmaFocusRead]::GetWindowThreadProcessId($fg,[ref]$fgProcess)
$interference=($fg -ne [IntPtr]::Zero -and ($fg -eq [AcmaFocusRead]::GetConsoleWindow() -or $fgProcess -eq [Diagnostics.Process]::GetCurrentProcess().Id))
if($interference){
 $result.window_foreground=@{status='unknown';reason='observer console has foreground; measurement disturbed';observer_interference=$true}
 $result.control_focus=@{status='unknown';reason='observer interference; not evidence that target activation failed'}
 $result.selection=$result.control_focus.Clone()
 $result|ConvertTo-Json -Depth 8 -Compress
 exit 0
}
if($fg -eq [IntPtr]::Zero){$result.window_foreground=@{status='unknown';reason='no foreground window'}}else{
 $result.window_foreground=@{status='known';is_target=($fg -eq $target);window_id=$fg.ToInt64()}
}
if($fg -eq $target){
 [uint32]$foregroundPid=0
 $thread=[AcmaFocusRead]::GetWindowThreadProcessId($fg,[ref]$foregroundPid)
 $gui=New-Object AcmaFocusRead+Gui
 $gui.size=[Runtime.InteropServices.Marshal]::SizeOf($gui)
 if([AcmaFocusRead]::GetGUIThreadInfo($thread,[ref]$gui) -and $gui.focus -ne [IntPtr]::Zero){
  if($gui.focus -eq $target -or [AcmaFocusRead]::IsChild($target,$gui.focus)){
   $result.control_focus=@{status='known';native_window_id=$gui.focus.ToInt64();belongs_to_target=$true;label_status='unknown'}
   try {
    $element=[Windows.Automation.AutomationElement]::FocusedElement
    # Verify ancestry before reading text/control metadata. Do not inspect another app.
    $ancestor=$element;$belongs=$false
    for($i=0;$null -ne $ancestor -and $i -lt 30;$i++){
     if($ancestor.Current.NativeWindowHandle -eq $targetWindowId){$belongs=$true;break}
     $ancestor=[Windows.Automation.TreeWalker]::RawViewWalker.GetParent($ancestor)
    }
    if($belongs -and -not $element.Current.IsPassword){
     $result.control_focus.label_status='known'
     $result.control_focus.label=$element.Current.Name
     $result.control_focus.role=$element.Current.ControlType.ProgrammaticName
     $result.control_focus.automation_id=$element.Current.AutomationId
     if($element.Current.ClassName -eq 'Edit' -and $element.Current.NativeWindowHandle -ne 0){
      $range=[AcmaFocusRead]::EditSelection([IntPtr]$element.Current.NativeWindowHandle)
      if($null -ne $range -and $range[0] -ge 0 -and $range[1] -ge $range[0]){
       $result.selection=@{status='known';source='EM_GETSEL';start=$range[0];end=$range[1];length=($range[1]-$range[0]);is_empty=($range[1]-eq $range[0])}
      }
     }
     if($result.selection.status -eq 'unknown'){
      $pattern=$null
      if($element.TryGetCurrentPattern([Windows.Automation.TextPattern]::Pattern,[ref]$pattern)){
       $ranges=$pattern.GetSelection();$length=0;$limited=$false
       foreach($range in $ranges){$sample=$range.GetText(4097);$length+=$sample.Length;if($sample.Length -gt 4096){$limited=$true}}
       if($ranges.Count -gt 0){
        $result.selection=@{status='known';source='UIA TextPattern';range_count=$ranges.Count;is_empty=($length-eq 0);length_truncated=$limited}
        if($limited){$result.selection.length_at_least=$length}else{$result.selection.length=$length}
       }else{$result.selection=@{status='unknown';reason='provider returned no selection ranges'}}
      }
     }
    }
   }catch{$result.selection=@{status='unknown';reason='UIA selection unavailable'}}
  }
 }
}else{
 $result.control_focus=@{status='unknown';reason='target is not foreground; other app not inspected'}
 $result.selection=$result.control_focus.Clone()
}
$result|ConvertTo-Json -Depth 8 -Compress
