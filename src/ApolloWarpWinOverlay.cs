using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;

internal sealed class ApolloWarpWinOverlay : Form
{
    private static readonly string StateDirectory =
        Environment.GetEnvironmentVariable("APOLLO_WARP_STATE_DIR") ??
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ApolloWarp");

    private static Dictionary<string, object> Settings(string file)
    {
        string path = Path.Combine(StateDirectory, file);
        if (!File.Exists(path)) return new Dictionary<string, object>();
        return new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(File.ReadAllText(path));
    }

    private static string SharedToken()
    {
        string environmentToken = Environment.GetEnvironmentVariable("APOLLO_WARP_TOKEN");
        if (!String.IsNullOrEmpty(environmentToken)) return environmentToken;
        foreach (string file in new[] { "client.json", "agent.json" })
        {
            object value;
            if (Settings(file).TryGetValue("token", out value) && value is string && (string)value != "")
                return (string)value;
        }
        return "";
    }

    private readonly ContextMenuStrip menu = new ContextMenuStrip();
    private readonly NotifyIcon tray = new NotifyIcon();
    private readonly ToolStripMenuItem hosts = new ToolStripMenuItem();
    private readonly string python, cli;
    private string target;
    private bool busy, dragged;
    private Point dragStart, windowStart;
    private Preview preview;

    [STAThread]
    private static void Main(string[] args)
    {
        bool first;
        using (var instance = new Mutex(true, @"Local\ApolloWarpOverlay", out first))
        {
            if (!first) return;
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            if (args.Length != 2 || !File.Exists(args[0]) || !File.Exists(args[1]))
            {
                MessageBox.Show("Launch ApolloWarp using the shortcut created by the Windows installer.",
                    "ApolloWarp", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }
            Application.Run(new ApolloWarpWinOverlay(args[0], args[1]));
        }
    }

    private ApolloWarpWinOverlay(string python, string cli)
    {
        this.python = python;
        this.cli = cli;
        Text = "ApolloWarp";
        AccessibleName = Text;
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        ClientSize = new Size(44, 44);
        TopMost = true;
        ShowInTaskbar = false;
        Opacity = 0.86;
        BackColor = Color.FromArgb(25, 66, 87);
        ForeColor = Color.White;
        Cursor = Cursors.Hand;
        using (var shape = new System.Drawing.Drawing2D.GraphicsPath())
        {
            shape.AddEllipse(ClientRectangle);
            Region = new Region(shape);
        }
        SetStyle(ControlStyles.OptimizedDoubleBuffer | ControlStyles.UserPaint, true);
        Location = new Point(Screen.PrimaryScreen.WorkingArea.Right - Width,
                             Screen.PrimaryScreen.WorkingArea.Top + 180);

        menu.Items.Add(hosts);
        menu.Opening += (sender, args) => RefreshHosts();
        menu.Items.Add(Action("🔍 自动发现局域网/ZeroTier 主机 (Discover Hosts)", "discover", "--save"));
        menu.Items.Add(Action("连入", "connect"));
        menu.Items.Add(Action("断开", "disconnect"));
        menu.Items.Add(Group("🕶 物理屏黑屏防窥", "privacy", "开启", "on", "关闭", "off"));
        var presets = new ToolStripMenuItem("分辨率与刷新率");
        foreach (string preset in new[] { "retina_auto", "2560x1440@120", "3840x2160@60", "1920x1080@120" })
            presets.DropDownItems.Add(Action(preset, "resolution", preset));
        menu.Items.Add(presets);
        menu.Items.Add(Group("🎨 YUV 4:4:4 锐利文字", "yuv444", "开启", "on", "关闭", "off"));
        menu.Items.Add(Group("⌨ Cmd ⇄ Ctrl 映射", "swap-keys", "开启", "on", "关闭", "off"));
        menu.Items.Add(Group("🪟 虚拟副屏", "monitors", "1 屏", "1", "2 屏", "2"));
        menu.Items.Add("打开副屏预览", null, (sender, args) => ShowPreview());
        menu.Items.Add(Group("剪贴板", "clipboard", "推送到主机", "push", "从主机拉取", "pull"));
        menu.Items.Add(Action("重启远端串流服务", "restart"));
        menu.Items.Add(new ToolStripSeparator());
        menu.Items.Add("退出 ApolloWarp", null, (sender, args) => Close());

        tray.Icon = SystemIcons.Application;
        tray.ContextMenuStrip = menu;
        tray.MouseClick += (sender, args) => {
            if (args.Button == MouseButtons.Left) menu.Show(Cursor.Position);
        };
        RefreshHosts();
        tray.Visible = true;
        Snap();
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    protected override void OnPaint(PaintEventArgs args)
    {
        base.OnPaint(args);
        using (var font = new Font(FontFamily.GenericSansSerif, 16, FontStyle.Bold))
            TextRenderer.DrawText(args.Graphics, "W", font, ClientRectangle, ForeColor,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
    }

    protected override void OnMouseDown(MouseEventArgs args)
    {
        base.OnMouseDown(args);
        if (args.Button != MouseButtons.Left) return;
        dragStart = Cursor.Position;
        windowStart = Location;
        dragged = false;
        Capture = true;
    }

    protected override void OnMouseMove(MouseEventArgs args)
    {
        base.OnMouseMove(args);
        if (!Capture || args.Button != MouseButtons.Left) return;
        Point point = Cursor.Position;
        int dx = point.X - dragStart.X, dy = point.Y - dragStart.Y;
        dragged |= Math.Abs(dx) + Math.Abs(dy) > 4;
        if (dragged) Location = new Point(windowStart.X + dx, windowStart.Y + dy);
    }

    protected override void OnMouseUp(MouseEventArgs args)
    {
        base.OnMouseUp(args);
        if (args.Button == MouseButtons.Left)
        {
            Capture = false;
            if (dragged) Snap();
            else menu.Show(Cursor.Position);
        }
        if (args.Button == MouseButtons.Right) menu.Show(Cursor.Position);
    }

    private void Snap()
    {
        Rectangle area = Screen.FromRectangle(Bounds).WorkingArea;
        Left = Left + Width / 2 < area.Left + area.Width / 2 ? area.Left : area.Right - Width;
        Top = Math.Max(area.Top, Math.Min(Top, area.Bottom - Height));
    }

    private void RefreshHosts()
    {
        List<string> names;
        try { names = new List<string>(Settings("hosts.json").Keys); }
        catch (Exception error)
        {
            hosts.Text = "目标主机 · " + error.Message;
            return;
        }
        names.Sort(StringComparer.Ordinal);
        if (!names.Contains(target)) target = names.Count > 0 ? names[0] : null;
        hosts.DropDownItems.Clear();
        foreach (string name in names)
        {
            string selected = name;
            var item = new ToolStripMenuItem(name, null, (sender, args) => {
                if (target != selected && preview != null) preview.Close();
                target = selected;
                RefreshHosts();
            });
            item.Checked = name == target;
            hosts.DropDownItems.Add(item);
        }
        hosts.Text = "目标主机 · " + (target ?? "未配置");
        tray.Text = "ApolloWarp";
    }

    private ToolStripMenuItem Action(string title, params string[] args)
    {
        return new ToolStripMenuItem(title, null, async (sender, eventArgs) => await RunAction(args));
    }

    private ToolStripMenuItem Group(string title, string command, string first, string firstValue,
                                    string second, string secondValue)
    {
        var group = new ToolStripMenuItem(title);
        group.DropDownItems.Add(Action(first, command, firstValue));
        group.DropDownItems.Add(Action(second, command, secondValue));
        return group;
    }

    private async Task RunAction(string[] args)
    {
        if (busy)
        {
            tray.ShowBalloonTip(2000, "ApolloWarp", "上一条命令仍在运行", ToolTipIcon.Info);
            return;
        }
        string selected = target;
        busy = true;
        try
        {
            await Task.Run(() => RunCLI(selected, args));
            if (IsDisposed) return;
            if (args[0] == "discover") RefreshHosts();
            if (selected != target || args[0] != "monitors") return;
            if (args[1] == "2") ShowPreview();
            else if (preview != null) preview.Close();
        }
        catch (Exception error)
        {
            if (!IsDisposed)
                MessageBox.Show(this, (selected ?? "ApolloWarp") + " — " + error.Message,
                    "ApolloWarp", MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        finally { busy = false; }
    }

    private static string QuoteArgument(string value)
    {
        // Windows doubles backslashes immediately before a quote or the closing delimiter.
        return "\"" + System.Text.RegularExpressions.Regex.Replace(value, @"(\\*)(""|$)",
            match => match.Groups[1].Value + match.Value.Replace("\"", "\\\"")) + "\"";
    }

    private string RunCLI(string selected, params string[] args)
    {
        string options = QuoteArgument(cli);
        if (selected != null) options += " " + QuoteArgument("--target=" + selected);
        options += " " + string.Join(" ", args);
        var info = new ProcessStartInfo(python, options) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        using (var process = Process.Start(info))
        {
            process.StandardInput.Close();
            var output = process.StandardOutput.ReadToEndAsync();
            var error = process.StandardError.ReadToEndAsync();
            if (!process.WaitForExit(90000))
            {
                if (!process.HasExited) process.Kill();
                throw new TimeoutException("命令运行超时");
            }
            if (process.ExitCode != 0)
            {
                string detail = error.Result.Trim();
                throw new InvalidOperationException(detail.Length == 0
                    ? "命令退出码 " + process.ExitCode : detail);
            }
            return output.Result;
        }
    }

    private void ShowPreview()
    {
        if (preview != null) { preview.Activate(); return; }
        string selected = target;
        if (selected == null)
        {
            tray.ShowBalloonTip(3000, "ApolloWarp", "请先配网并发现主机", ToolTipIcon.Info);
            return;
        }
        preview = new Preview(selected, () => RunCLI(selected, "status"));
        preview.FormClosed += (sender, args) => preview = null;
        preview.Show();
    }

    protected override void OnFormClosed(FormClosedEventArgs args)
    {
        if (preview != null) preview.Close();
        tray.Visible = false;
        tray.Dispose();
        menu.Dispose();
        base.OnFormClosed(args);
    }

    private sealed class Preview : Form
    {
        private readonly PictureBox image = new PictureBox();
        private readonly Label status = new Label();
        private readonly System.Windows.Forms.Timer timer = new System.Windows.Forms.Timer();
        private Uri endpoint;
        private bool fetching;

        internal Preview(string host, Func<string> getStatus)
        {
            Text = host + " · 副屏预览";
            ClientSize = new Size(760, 450);
            image.Dock = DockStyle.Fill;
            image.SizeMode = PictureBoxSizeMode.Zoom;
            image.BackColor = Color.Black;
            status.Dock = DockStyle.Bottom;
            status.Text = "正在查找副屏…";
            status.AutoEllipsis = true;
            Controls.Add(image);
            Controls.Add(status);
            timer.Interval = 1000;
            timer.Tick += async (sender, args) => await RefreshFrame();
            Shown += async (sender, args) => {
                try
                {
                    string result = await Task.Run(getStatus);
                    if (IsDisposed) return;
                    var values = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(result);
                    endpoint = new UriBuilder("http", (string)values["host"], Convert.ToInt32(values["port"]),
                                              "/api/display/secondary-frame").Uri;
                    timer.Start();
                    await RefreshFrame();
                }
                catch (Exception error) { if (!IsDisposed) status.Text = error.Message; }
            };
        }

        private Image DownloadFrame()
        {
            var request = (HttpWebRequest)WebRequest.Create(endpoint);
            string token = SharedToken();
            if (token.Length > 0) request.Headers["X-Warp-Token"] = token;
            request.Timeout = 5000;
            request.ReadWriteTimeout = 5000;
            request.AllowAutoRedirect = false;
            request.Proxy = null;
            try
            {
                using (var response = request.GetResponse())
                using (var stream = response.GetResponseStream())
                using (var frame = Image.FromStream(stream))
                    return new Bitmap(frame);
            }
            catch (WebException error)
            {
                if (error.Response == null) throw;
                using (var response = error.Response)
                using (var reader = new StreamReader(response.GetResponseStream()))
                {
                    var values = new JavaScriptSerializer()
                        .Deserialize<Dictionary<string, object>>(reader.ReadToEnd());
                    object detail;
                    if (values != null && values.TryGetValue("error", out detail))
                        throw new InvalidOperationException(Convert.ToString(detail));
                }
                throw;
            }
        }

        private async Task RefreshFrame()
        {
            if (fetching) return;
            fetching = true;
            try
            {
                Image frame = await Task.Run(() => DownloadFrame());
                if (IsDisposed) { frame.Dispose(); return; }
                if (image.Image != null) image.Image.Dispose();
                image.Image = frame;
                status.Text = "副屏 2 · 预览";
            }
            catch (Exception error)
            {
                if (!IsDisposed)
                {
                    if (image.Image != null) image.Image.Dispose();
                    image.Image = null;
                    status.Text = error.Message;
                }
            }
            finally { fetching = false; }
        }

        protected override void OnFormClosed(FormClosedEventArgs args)
        {
            timer.Dispose();
            if (image.Image != null) image.Image.Dispose();
            base.OnFormClosed(args);
        }
    }
}
