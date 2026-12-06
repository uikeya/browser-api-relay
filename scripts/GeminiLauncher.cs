using System;
using System.Windows.Forms;

internal static class GeminiLauncher
{
    private const int QueuedTask = 2;
    private const int RunningTask = 4;

    [STAThread]
    private static int Main(string[] args)
    {
        bool checkOnly = args.Length == 1 && args[0] == "--check";
        if (args.Length > 0 && !checkOnly)
            return 2;

        try
        {
            dynamic scheduler = Activator.CreateInstance(Type.GetTypeFromProgID("Schedule.Service", true));
            scheduler.Connect();
            dynamic root = scheduler.GetFolder(@"\");
            dynamic browser = RequireTask(root, "Browser API Relay Chrome");
            dynamic proxy = RequireTask(root, "Browser API Relay Proxy");

            if (!checkOnly)
            {
                StartIfIdle(browser);
                StartIfIdle(proxy);
            }

            return 0;
        }
        catch (Exception error)
        {
            if (!checkOnly)
                MessageBox.Show("无法启动 Gemini 计划任务。\r\n\r\n" + error.Message,
                    "Gemini Launcher", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    private static dynamic RequireTask(dynamic folder, string name)
    {
        dynamic task = folder.GetTask(name);
        if (!task.Enabled || !task.Definition.Settings.AllowDemandStart)
            throw new InvalidOperationException("任务未启用或不允许手动启动：" + name);
        return task;
    }

    private static void StartIfIdle(dynamic task)
    {
        int state = task.State;
        if (state != QueuedTask && state != RunningTask)
            task.Run(null);
    }
}
