using System;
using System.Diagnostics;
using System.Drawing;
using System.Threading;
using System.Windows.Forms;

internal static class NativeWriteFixture
{
    private const string Initial = "ACMA-P4-NativeWrite";
    private const string Complete = "ACMA-P4-NativeWrite-Applied";

    private static string Signal(string pid, string started)
    {
        return @"Global\ACMA-P4-NativeWrite-" + pid + "-" + started;
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length > 0)
        {
            int pid;
            long started;
            if (args.Length != 3 || args[0] != "--apply" ||
                !Int32.TryParse(args[1], out pid) || pid <= 0 ||
                !Int64.TryParse(args[2], out started) || started <= 0)
                return 2;
            try
            {
                using (Process target = Process.GetProcessById(pid))
                    if (target.StartTime.ToUniversalTime().Ticks != started)
                        return 3;
                using (EventWaitHandle ready = EventWaitHandle.OpenExisting(Signal(args[1], args[2])))
                    return ready.Set() ? 0 : 5;
            }
            catch (WaitHandleCannotBeOpenedException) { return 4; }
            catch (ArgumentException) { return 3; }
        }
        Application.EnableVisualStyles();
        using (Process self = Process.GetCurrentProcess())
        using (var signal = new EventWaitHandle(false, EventResetMode.AutoReset,
               Signal(self.Id.ToString(), self.StartTime.ToUniversalTime().Ticks.ToString())))
        using (var form = new Form { Text = Initial, ClientSize = new Size(480, 260) })
        using (var button = new Button { Text = "Apply fixture change", Bounds = new Rectangle(40, 90, 180, 42) })
        using (var timer = new System.Windows.Forms.Timer { Interval = 100 })
        {
            Action apply = () => form.Text = Complete;
            button.Click += (sender, evt) => apply();
            timer.Tick += (sender, evt) => { if (signal.WaitOne(0)) apply(); };
            form.Controls.Add(button);
            timer.Start();
            Application.Run(form);
        }
        return 0;
    }
}
