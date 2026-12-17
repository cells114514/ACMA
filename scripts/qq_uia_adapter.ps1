param(
  [int]$Seconds = 1800,
  [string]$Url = 'http://127.0.0.1:8767',
  [int]$BucketSeconds = 5,
  [int]$DebounceMs = 2000,
  [string]$OutboxDirectory = (Join-Path $env:LOCALAPPDATA 'ACMA-QQ-Signal')
)
# QQ UIA 适配器：把窗口内结构变化/未读变化转换成“可能有新消息”的信号。
# 通用通知按窗口和时间桶去重。文本变化另按内容去重，避免被通用通知覆盖。
$ErrorActionPreference = 'Continue'
$dir = $OutboxDirectory
[IO.Directory]::CreateDirectory($dir) | Out-Null
$outbox = Join-Path $dir 'uia-outbox.jsonl'
$tokenFile = Join-Path $dir 'ingest.token'
Add-Type -ReferencedAssemblies 'UIAutomationClient', 'UIAutomationTypes' -TypeDefinition @'
using System;using System.Collections.Generic;using System.Text;using System.IO;using System.Threading;using System.Diagnostics;using System.Runtime.InteropServices;using System.Windows.Automation;
using System.Security.Cryptography;
public class UQ{
 public static string outbox; static int[] pids=new int[0]; static HashSet<long> att=new HashSet<long>();
 static Dictionary<string,DateTime> sent=new Dictionary<string,DateTime>();
 static Dictionary<long,HashSet<string>> snapshots=new Dictionary<long,HashSet<string>>();
 static Dictionary<long,List<string>> priorLabels=new Dictionary<long,List<string>>();
 static int bucketSeconds=5; static int debounceMs=2000; static readonly object gate=new object();
 delegate bool EP(IntPtr h,IntPtr l);
 [DllImport("user32.dll")] static extern int GetMessage(out MSG m,IntPtr h,uint a,uint b);
 [DllImport("user32.dll")] static extern bool TranslateMessage(ref MSG m);
 [DllImport("user32.dll")] static extern IntPtr DispatchMessage(ref MSG m);
 [DllImport("user32.dll")] static extern UIntPtr SetTimer(IntPtr h,UIntPtr id,uint ms,IntPtr cb);
 [DllImport("user32.dll")] static extern bool EnumWindows(EP p,IntPtr l);
 [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h,out uint p);
 [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
 [DllImport("user32.dll",CharSet=CharSet.Unicode)] static extern int GetWindowText(IntPtr h,StringBuilder s,int n);
 struct MSG{public IntPtr h;public uint m;public UIntPtr w;public IntPtr l;public uint t;public int x;public int y;public uint reserved;}
 static string B64(string s){return Convert.ToBase64String(Encoding.UTF8.GetBytes(s==null?"":s));}
 static string T(IntPtr h){var b=new StringBuilder(300);GetWindowText(h,b,300);return b.ToString();}
 static void Refresh(){var l=new List<int>();foreach(var p in Process.GetProcessesByName("QQ")){l.Add(p.Id);p.Dispose();}pids=l.ToArray();}
 static void Emit(string kind,IntPtr hwnd,string name,string cls,string extra){
   try{
     var now=DateTime.UtcNow; long bucket=(long)(now.Subtract(new DateTime(1970,1,1)).TotalSeconds/bucketSeconds);
     if(hwnd==IntPtr.Zero)return;
     string key=hwnd.ToInt64()+":"+bucket;
     bool snapshot=kind=="snapshot-change";
     if(snapshot){
       using(var hash=SHA256.Create()){
         key+=":"+Convert.ToBase64String(hash.ComputeHash(Encoding.UTF8.GetBytes(name)));
       }
     }
     lock(gate){
       DateTime last;
       if(sent.ContainsKey(key))return;
       string debounceKey="window:"+hwnd.ToInt64();
       if(!snapshot&&sent.TryGetValue(debounceKey,out last)&&(now-last).TotalMilliseconds<debounceMs)return;
       string sid="uia:"+key;
     string line="{\"kind\":\"signal\",\"id\":\""+sid+":"+kind+"\",\"channel\":\"uia\",\"source_id\":\""+sid+"\","+
       "\"payload\":{\"event\":\""+kind+"\",\"window_b64\":\""+B64(T(hwnd))+"\",\"name_b64\":\""+B64(name)+"\",\"class_b64\":\""+B64(cls)+"\",\"detail_b64\":\""+B64(extra)+"\"},"+
       "\"observed_at\":\""+now.ToString("o")+"\"}\n";
       File.AppendAllText(outbox,line,new UTF8Encoding(false));
       if(sent.Count>4000)sent.Clear();
       if(!snapshot)sent[debounceKey]=now;
       sent[key]=now;
     }
   }catch{}
 }
 static void St(IntPtr h,object s,StructureChangedEventArgs e){try{var el=(AutomationElement)s;var c=el.Current;
   if(c.ClassName!=null&&c.ClassName.Contains("msg-list-item")){Emit("list-item",h,c.Name,c.ClassName,e.StructureChangeType.ToString());return;}
   if(string.IsNullOrEmpty(c.ClassName)&&!string.IsNullOrEmpty(c.Name)&&c.Name.Length<200){Emit("text-node",h,c.Name,c.ClassName,e.StructureChangeType.ToString());}
 }catch{}}
 static void Pr(IntPtr h,object s,AutomationPropertyChangedEventArgs e){try{var el=(AutomationElement)s;var c=el.Current;
   if(c.ClassName=="nav-item"&&!string.IsNullOrEmpty(c.Name)&&c.Name.Contains("消息")){Emit("unread",h,c.Name,c.ClassName,(e.NewValue==null?"":e.NewValue.ToString()));}
 }catch{}}
 // Only accept a second copy inside an incoming bubble. A chat switch
 // alone exposes history but does not change the existing sidebar preview.
 static bool Inbound(AutomationElement node){
   var walk=TreeWalker.RawViewWalker;
   for(int j=0;j<12 && node!=null;j++){
     string cls=node.Current.ClassName??"";
     if(cls.StartsWith("msg-content-container"))return cls.Contains("container--others");
     node=walk.GetParent(node);
   }
   return false;
 }
 public static bool FreshPair(string stamp,string preview,HashSet<string> old,DateTime local){
   if(old==null || String.IsNullOrWhiteSpace(preview))return false;
   if(old.Contains(preview)||old.Contains(stamp))return false;
   for(int minute=0;minute<=4;minute++)
     if(stamp==local.AddMinutes(-minute).ToString("HH:mm",System.Globalization.CultureInfo.InvariantCulture))return true;
   return false;
 }
 public static string Candidate(List<string> prior,List<string> labels,Func<int,bool> inbound,DateTime local){
     var previous=new HashSet<string>(prior);
     string candidate=null;
     // The recent row has time then preview. Require both to have changed,
     // the same preview in an inbound bubble, and an uninterrupted baseline.
     if(previous.Count>0){
       for(int i=2;i<labels.Count;i++){
         int pos=prior.IndexOf(labels[i-2]);
         if(pos<0 || pos+2>=prior.Count || prior[pos+1].Length!=5 || prior[pos+1][2]!=':' ||
            prior[pos+2]==labels[i])continue;
         if(!FreshPair(labels[i-1],labels[i],previous,local))continue;
         int last=labels.LastIndexOf(labels[i]);
         if(last<=i || !inbound(last) || inbound(i))continue;
         if(candidate!=null){candidate=null;break;}
         candidate=labels[i];
       }
     }
     return candidate;
 }
 static void Sample(IntPtr h,AutomationElement root){
   if(!IsWindowVisible(h)){snapshots.Remove(h.ToInt64());priorLabels.Remove(h.ToInt64());return;}
   var nodes=root.FindAll(TreeScope.Descendants,
       new PropertyCondition(AutomationElement.ControlTypeProperty,ControlType.Text));
   var current=new HashSet<string>();
   var labels=new List<string>();
   var elements=new List<AutomationElement>();
   for(int i=0;i<Math.Min(nodes.Count,250);i++){
     try{var name=nodes[i].Current.Name; if(!String.IsNullOrEmpty(name)&&name.Length<=200){current.Add(name);labels.Add(name);elements.Add(nodes[i]);}}catch(ElementNotAvailableException){}
   }
   long key=h.ToInt64(); HashSet<string> previous;
   List<string> prior;
   if(snapshots.TryGetValue(key,out previous) && priorLabels.TryGetValue(key,out prior)){
     string candidate=nodes.Count<=250 ? Candidate(prior,labels,idx=>Inbound(elements[idx]),DateTime.Now) : null;
     foreach(string name in current){
       if(!previous.Contains(name))Emit("snapshot-change",h,name,"",name==candidate?"fresh-sidebar-inbound":"bounded-visible-QQ-text");
     }
   }
   snapshots[key]=current;
   priorLabels[key]=labels;
 }
 static void Attach(){
   Refresh();
   var live=new HashSet<long>();
   EnumWindows((h,l)=>{uint pid;GetWindowThreadProcessId(h,out pid);
     if(Array.IndexOf(pids,(int)pid)<0)return true;
     long k=h.ToInt64();live.Add(k);
     AutomationElement el;
     try{el=AutomationElement.FromHandle(h);}catch(ElementNotAvailableException){return true;}
     try{
       if(!att.Contains(k)){
         Automation.AddStructureChangedEventHandler(el,TreeScope.Subtree,(s,e)=>St(h,s,e));
         Automation.AddAutomationPropertyChangedEventHandler(el,TreeScope.Subtree,(s,e)=>Pr(h,s,e),AutomationElement.NameProperty);
         att.Add(k);
       }
     }catch{}
     try{Sample(h,el);}catch(ElementNotAvailableException){}catch(COMException){}
     return true;},IntPtr.Zero);
   att.IntersectWith(live);
   foreach(long k in new List<long>(snapshots.Keys)){if(!live.Contains(k)){snapshots.Remove(k);priorLabels.Remove(k);}}
 }
 public static void Run(string path,int secs,int bucket,int debounce){
   outbox=path;bucketSeconds=bucket;debounceMs=debounce;
   var t=new Thread(()=>{
     Attach();SetTimer(IntPtr.Zero,(UIntPtr)11,4000,IntPtr.Zero);
     MSG m;var end=DateTime.UtcNow.AddSeconds(secs);
     while(DateTime.UtcNow<end&&GetMessage(out m,IntPtr.Zero,0,0)>0){if(m.m==0x113)Attach();TranslateMessage(ref m);DispatchMessage(ref m);}
   });
   t.IsBackground=true;t.SetApartmentState(ApartmentState.STA);t.Start();
   while(t.IsAlive)Thread.Sleep(500);
 }
}
'@

$token = ''
if (Test-Path $tokenFile) { $token = (Get-Content $tokenFile -Raw).Trim() }
Add-Content -LiteralPath $outbox -Value (@{ kind = 'start'; t = (Get-Date).ToString('o'); url = $Url } | ConvertTo-Json -Compress) -Encoding UTF8

$push = Start-Job -ScriptBlock {
  param($outbox, $url, $token, $Seconds)
  $sent = @{}
  $fail = 0
  $until = [DateTime]::UtcNow.AddSeconds($Seconds)
  while ([DateTime]::UtcNow -lt $until) {
    $pending = @()
    if (Test-Path $outbox) {
      $rows = @(Get-Content $outbox -Encoding UTF8 | ForEach-Object {
        if ($_){ try { $_.TrimStart([char]0xFEFF) | ConvertFrom-Json -ErrorAction Stop } catch {} }
      })
      foreach ($o in $rows) {
        if ($o.kind -eq 'sent') { foreach ($id in $o.ids) { $sent[[string]$id] = $true } }
      }
      $selected = @{}
      foreach ($o in $rows) {
        $source = [string]$o.source_id
        if ($o.kind -ne 'signal' -or -not $source -or $sent.ContainsKey([string]$o.id) -or
            $sent.ContainsKey($source) -or $selected.ContainsKey($source)) { continue }
        $selected[$source] = $true
        $pending += $o
        if ($pending.Count -ge 50) { break }
      }
    }
    if ($pending.Count -gt 0 -and $token -and $url) {
      $body = @{ events = @($pending | ForEach-Object { @{ channel = $_.channel; source_id = $_.source_id; payload = $_.payload; observed_at = $_.observed_at } }) } | ConvertTo-Json -Compress -Depth 8
      try {
        $r = Invoke-RestMethod -Method Post -Uri ($url + '/api/qq/signals') -TimeoutSec 10 -Headers @{ Authorization = 'Bearer ' + $token } -ContentType 'application/json; charset=utf-8' -Body ([Text.Encoding]::UTF8.GetBytes($body))
        $ids = @($r.results | Where-Object { $_.state -in @('accepted','duplicate') } | ForEach-Object { $_.source_id })
        if ($ids.Count) {
          Add-Content -LiteralPath $outbox -Value (@{ kind = 'sent'; ids = $ids; accepted = $r.accepted; duplicate = $r.duplicate } | ConvertTo-Json -Compress) -Encoding UTF8
        }
        $fail = 0
      } catch { $fail++; Start-Sleep -Seconds ([Math]::Min(60, 5 * $fail)) }
    }
    Start-Sleep -Seconds 2
  }
} -ArgumentList $outbox, $Url, $token, $Seconds

try { [UQ]::Run($outbox, $Seconds, $BucketSeconds, $DebounceMs) } finally {
  Stop-Job $push -ErrorAction SilentlyContinue
  Remove-Job $push -Force -ErrorAction SilentlyContinue
}
