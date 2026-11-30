using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.IO;
using System.Net;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Json = System.Collections.Generic.Dictionary<string, object>;
using UiTimer = System.Windows.Forms.Timer;

internal static class WarpTheme
{
    internal static readonly Color Background = Color.FromArgb(14, 17, 23);
    internal static readonly Color Card = Color.FromArgb(23, 28, 38);
    internal static readonly Color Control = Color.FromArgb(34, 44, 59);
    internal static readonly Color Line = Color.FromArgb(48, 59, 77);
    internal static readonly Color Text = Color.FromArgb(239, 244, 255);
    internal static readonly Color Muted = Color.FromArgb(167, 180, 199);
    internal static readonly Color Accent = Color.FromArgb(108, 229, 218);
    internal static readonly Color Danger = Color.FromArgb(255, 141, 159);
    private static readonly Font Body = new Font("Segoe UI", 9);
    private static readonly Font Heading = new Font("Segoe UI", 12, FontStyle.Bold);
    private static readonly Font Title = new Font("Segoe UI", 19, FontStyle.Bold);

    internal static void Style(Form form)
    {
        form.BackColor = Background;
        form.ForeColor = Text;
        form.Font = Body;
        form.AutoScaleMode = AutoScaleMode.Dpi;
    }

    internal static Label Label(string text, bool heading = false, bool title = false)
    {
        return new Label {
            Text = text, Dock = DockStyle.Fill, ForeColor = Text, AutoEllipsis = true,
            TextAlign = ContentAlignment.MiddleLeft, Font = title ? Title : heading ? Heading : Body
        };
    }

    internal static Label Notice()
    {
        var label = Label("");
        label.ForeColor = Muted;
        label.BackColor = Card;
        label.Padding = new Padding(10, 0, 8, 0);
        return label;
    }

    internal static Button Button(string text, Action action, Color? accent = null)
    {
        var button = new Button {
            Text = text, AutoEllipsis = true, Dock = DockStyle.Fill, Margin = new Padding(3),
            FlatStyle = FlatStyle.Flat, UseVisualStyleBackColor = false,
            BackColor = accent ?? Control, ForeColor = accent.HasValue ? Background : Text,
            Cursor = Cursors.Hand
        };
        button.FlatAppearance.BorderColor = accent ?? Line;
        button.FlatAppearance.MouseOverBackColor = accent.HasValue
            ? ControlPaint.Light(accent.Value) : Color.FromArgb(52, 67, 89);
        button.Click += delegate { action(); };
        return button;
    }

    internal static TableLayoutPanel Rows(params int[] heights)
    {
        var table = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = 1, RowCount = heights.Length };
        foreach (int height in heights)
            table.RowStyles.Add(height < 0 ? new RowStyle(SizeType.Percent, 100) : new RowStyle(SizeType.Absolute, height));
        return table;
    }

    internal static TableLayoutPanel Columns(params int[] widths)
    {
        var table = new TableLayoutPanel { Dock = DockStyle.Fill, ColumnCount = widths.Length, RowCount = 1 };
        int flexible = Array.FindAll(widths, value => value < 0).Length;
        foreach (int width in widths)
            table.ColumnStyles.Add(width < 0 ? new ColumnStyle(SizeType.Percent, 100f / flexible)
                                             : new ColumnStyle(SizeType.Absolute, width));
        return table;
    }
}

internal sealed class WarpCli
{
    internal readonly string StateDirectory = Path.GetFullPath(
        Environment.GetEnvironmentVariable("APOLLO_WARP_STATE_DIR") ??
        Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "ApolloWarp"));
    private readonly string[] arguments;
    private string python, cli;
    private bool launcher;

    internal WarpCli(string[] arguments)
    {
        this.arguments = arguments;
    }

    internal static Json Parse(string value)
    {
        var serializer = new JavaScriptSerializer { MaxJsonLength = Int32.MaxValue };
        return serializer.Deserialize<Json>(value) ?? new Json();
    }

    internal Json Read(string file)
    {
        try { return Parse(File.ReadAllText(Path.Combine(StateDirectory, file), Encoding.UTF8)); }
        catch (FileNotFoundException) { return new Json(); }
        catch (DirectoryNotFoundException) { return new Json(); }
    }

    internal string Token()
    {
        string token = Environment.GetEnvironmentVariable("APOLLO_WARP_TOKEN");
        if (!String.IsNullOrEmpty(token)) return token;
        token = Value(Read("client.json"), "token");
        return token.Length > 0 ? token : Value(Read("agent.json"), "token");
    }

    internal static string Value(Json values, string key, string fallback = "")
    {
        object value;
        return values != null && values.TryGetValue(key, out value) && value != null
            ? Convert.ToString(value, System.Globalization.CultureInfo.InvariantCulture) : fallback;
    }

    internal static bool Flag(Json values, string key, bool fallback = false)
    {
        bool parsed;
        return Boolean.TryParse(Value(values, key), out parsed) ? parsed : fallback;
    }

    internal static int Count(Json values)
    {
        int count;
        return Int32.TryParse(Value(values, "virtual_monitors"), out count) && count >= 1 && count <= 3 ? count : 0;
    }

    private static string FindExecutable(string name)
    {
        if (File.Exists(name)) return Path.GetFullPath(name);
        if (Path.GetFileName(name) != name) return null;
        var folders = new List<string> { AppDomain.CurrentDomain.BaseDirectory,
            Environment.GetFolderPath(Environment.SpecialFolder.Windows),
            Environment.SystemDirectory };
        folders.AddRange((Environment.GetEnvironmentVariable("PATH") ?? "").Split(Path.PathSeparator));
        foreach (string folder in folders)
        {
            if (String.IsNullOrWhiteSpace(folder)) continue;
            try
            {
                string path = Path.Combine(folder.Trim().Trim('"'), name);
                if (File.Exists(path)) return Path.GetFullPath(path);
            }
            catch (ArgumentException) { }
        }
        return null;
    }

    private void Resolve()
    {
        if (python != null) return;
        if (arguments.Length != 0 && arguments.Length != 2)
            throw new InvalidOperationException("Use no arguments or supply the Python executable and cli.py.");

        if (arguments.Length == 2)
        {
            if (!File.Exists(arguments[1]))
                throw new FileNotFoundException("The ApolloWarp CLI could not be found.");
            cli = Path.GetFullPath(arguments[1]);
        }
        else
        {
            foreach (string root in new[] { AppDomain.CurrentDomain.BaseDirectory,
                                           Environment.CurrentDirectory, StateDirectory })
            {
                for (var directory = new DirectoryInfo(root); directory != null; directory = directory.Parent)
                {
                    string path = Path.Combine(directory.FullName, "apollo_warp", "cli.py");
                    if (File.Exists(path)) { cli = path; break; }
                }
                if (cli != null) break;
            }
            if (cli == null)
                throw new FileNotFoundException("apollo_warp\\cli.py was not found. Open ApolloWarp from its release folder or installed shortcut.");
        }

        string[] candidates = arguments.Length == 2 ? new[] { arguments[0] } : new[] { "py.exe", "python.exe" };
        foreach (string candidate in candidates)
        {
            string executable = FindExecutable(candidate);
            if (executable == null) continue;
            bool useLauncher = String.Equals(Path.GetFileName(executable), "py.exe", StringComparison.OrdinalIgnoreCase);
            try
            {
                string version = RunProcess(executable, (useLauncher ? "-3 " : "") + "--version", 5000);
                if (!version.Contains("Python 3.")) continue;
                python = executable;
                launcher = useLauncher;
                return;
            }
            catch (InvalidOperationException) { }
            catch (TimeoutException) { }
            catch (Win32Exception) { }
        }
        throw new InvalidOperationException("Python 3 could not be launched. Install Python 3.9+ and make py.exe or python.exe available.");
    }

    private static string Quote(string value)
    {
        return "\"" + Regex.Replace(value, @"(\\*)(""|$)",
            match => match.Groups[1].Value + match.Value.Replace("\"", "\\\"")) + "\"";
    }

    internal string Run(string host, params string[] command)
    {
        Resolve();
        var options = new List<string> { Quote(cli), Quote("--state-dir=" + StateDirectory) };
        if (host != null) options.Add(Quote("--target=" + host));
        foreach (string part in command) options.Add(Quote(part));
        try
        {
            return RunProcess(python, (launcher ? "-3 " : "") + String.Join(" ", options.ToArray()), 90000).Trim();
        }
        catch (Exception error)
        {
            if (command[0] == "enroll")
                throw new InvalidOperationException("Could not enroll. Check the share code or token.", error);
            throw;
        }
    }

    private string RunProcess(string executable, string options, int timeout)
    {
        var info = new ProcessStartInfo(executable, options) {
            UseShellExecute = false, CreateNoWindow = true, RedirectStandardInput = true,
            RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        info.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
        using (var process = Process.Start(info))
        {
            process.StandardInput.Close();
            var output = Task.Factory.StartNew(() => process.StandardOutput.ReadToEnd(),
                CancellationToken.None, TaskCreationOptions.LongRunning, TaskScheduler.Default);
            var error = Task.Factory.StartNew(() => process.StandardError.ReadToEnd(),
                CancellationToken.None, TaskCreationOptions.LongRunning, TaskScheduler.Default);
            if (!process.WaitForExit(timeout))
            {
                if (!process.HasExited) process.Kill();
                throw new TimeoutException("The command timed out.");
            }
            if (!Task.WaitAll(new Task[] { output, error }, 3000))
                throw new TimeoutException("The command output did not close.");
            if (process.ExitCode != 0)
            {
                string detail = error.Result.Trim();
                throw new InvalidOperationException(detail.Length > 0 ? detail : "Command exited with code " + process.ExitCode);
            }
            return output.Result + (options.EndsWith("--version", StringComparison.Ordinal) ? error.Result : "");
        }
    }

    internal Image DownloadFrame(Json state)
    {
        var endpoint = new UriBuilder("http", Value(state, "host"), Int32.Parse(Value(state, "port")),
                                      "/api/display/secondary-frame").Uri;
        var request = (HttpWebRequest)WebRequest.Create(endpoint);
        string token = Token();
        if (token.Length > 0) request.Headers["X-Warp-Token"] = token;
        request.Timeout = request.ReadWriteTimeout = 3500;
        request.AllowAutoRedirect = false;
        request.Proxy = null;
        try
        {
            using (var response = request.GetResponse())
            using (var stream = response.GetResponseStream())
            using (var frame = Image.FromStream(stream, false, true))
                return new Bitmap(frame);
        }
        catch (WebException error)
        {
            if (error.Response == null) throw;
            using (var response = error.Response)
            using (var reader = new StreamReader(response.GetResponseStream()))
            {
                string message = Value(Parse(reader.ReadToEnd()), "error");
                if (message.Length > 0) throw new InvalidOperationException(message);
            }
            throw;
        }
    }
}

internal sealed class WarpComputer
{
    internal readonly string Name;
    internal readonly Json Metadata;
    internal Json State;
    internal string OfflineReason;
    internal DateTime Checked;
    internal WarpComputer(string name, Json metadata) { Name = name; Metadata = metadata; }
    internal bool Streaming { get { return WarpCli.Flag(State, "streaming"); } }
    internal string Status { get { return Streaming ? "●  Streaming" : State != null ? "●  Online" :
        OfflineReason != null ? "●  Unavailable" : "○  Checking"; } }
    internal bool CanTogglePrivacy { get { return State != null &&
        (WarpCli.Value(State, "app") != "Physical Mirror" || WarpCli.Value(State, "privacy_mode") == "on"); } }
    internal bool CanSetScreens
    {
        get
        {
            string backend = WarpCli.Value(State, "backend");
            return State != null && (WarpCli.Value(State, "app") == "Warp Desktop" ||
                                      (backend != "WindowsDisplay" && backend != "LinuxDisplay"));
        }
    }
}

internal sealed class ApolloWarpWinOverlay : Form
{
    private static readonly string[] Presets = { "retina_auto", "2560x1440@120", "3840x2160@60", "1920x1080@120" };
    private readonly WarpCli cli;
    private readonly ApolloWarpDashboard dashboard;
    private readonly HudPanel hud;
    private readonly NotifyIcon tray;
    private readonly UiTimer timer = new UiTimer { Interval = 1000 };
    private readonly List<WarpComputer> computers = new List<WarpComputer>();
    private Json preferences = new Json();
    private bool ready, busy, checking, fetching, dragged;
    private int revision;
    private Point dragStart, windowStart;
    private WarpComputer selected;

    internal IList<WarpComputer> Computers { get { return computers.AsReadOnly(); } }
    internal WarpComputer Selected { get { return selected; } }
    internal bool Ready { get { return ready && !busy; } }
    internal bool Preference(string setting) { return WarpCli.Flag(preferences, setting, true); }

    [STAThread]
    private static void Main(string[] args)
    {
        bool first;
        using (var instance = new Mutex(true, @"Local\ApolloWarpOverlay", out first))
        {
            if (!first) return;
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new ApolloWarpWinOverlay(args));
        }
    }

    private ApolloWarpWinOverlay(string[] args)
    {
        cli = new WarpCli(args);
        WarpTheme.Style(this);
        Text = "ApolloWarp";
        AccessibleName = "Open ApolloWarp HUD";
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        ClientSize = new Size(42, 42);
        TopMost = true;
        ShowInTaskbar = false;
        BackColor = WarpTheme.Background;
        Cursor = Cursors.Hand;
        DoubleBuffered = true;
        dashboard = new ApolloWarpDashboard(this);
        hud = new HudPanel(this);
        tray = new NotifyIcon { Text = "ApolloWarp · open dashboard", Icon = SystemIcons.Application, Visible = true };
        tray.MouseClick += (sender, e) => {
            if (e.Button == MouseButtons.Right) ToggleHud();
            if (e.Button == MouseButtons.Left) OpenDashboard();
        };
        Rectangle area = Screen.PrimaryScreen.WorkingArea;
        Location = new Point(area.Right - Width, area.Top + area.Height / 3);
        timer.Tick += delegate { RefreshStatus(); RefreshPreview(); };
        Shown += delegate {
            OpenDashboard();
            LoadComputers();
            Report("Starting ApolloWarp…");
            Work(() => cli.Run(null, "hosts"), (output, error) => {
                ready = error == null;
                if (ready)
                {
                    if (LoadComputers())
                        Report(computers.Count == 0 ? "Enroll this client or scan for computers." : "Ready");
                }
                else Report(error.Message, true);
                Render();
                timer.Start();
                RefreshStatus();
            });
        };
    }

    private static void Work<T>(Func<T> work, Action<T, Exception> done)
    {
        var worker = new BackgroundWorker();
        worker.DoWork += (sender, e) => e.Result = work();
        worker.RunWorkerCompleted += (sender, e) => {
            worker.Dispose();
            done(e.Error == null ? (T)e.Result : default(T), e.Error);
        };
        worker.RunWorkerAsync();
    }

    private bool LoadComputers()
    {
        try
        {
            Json stored = cli.Read("hosts.json");
            preferences = cli.Read("client.json");
            string name = selected == null ? null : selected.Name;
            var old = new Dictionary<string, WarpComputer>(StringComparer.Ordinal);
            foreach (var computer in computers) old.Add(computer.Name, computer);
            var names = new List<string>(stored.Keys);
            names.Sort(StringComparer.OrdinalIgnoreCase);
            var updated = new List<WarpComputer>();
            foreach (string key in names)
            {
                var metadata = stored[key] as Json;
                if (metadata == null) continue;
                WarpComputer existing;
                if (old.TryGetValue(key, out existing) && SameMetadata(existing.Metadata, metadata))
                    updated.Add(existing);
                else updated.Add(new WarpComputer(key, metadata));
            }
            if (!computers.Exists(computer => !updated.Contains(computer)) &&
                !updated.Exists(computer => !computers.Contains(computer))) return true;
            computers.Clear();
            computers.AddRange(updated);
            selected = computers.Find(computer => computer.Name == name) ??
                       (computers.Count > 0 ? computers[0] : null);
            dashboard.BuildComputers();
            hud.BuildComputers();
            return true;
        }
        catch (Exception error)
        {
            Report(error.Message, true);
            return false;
        }
    }

    private static bool SameMetadata(Json before, Json after)
    {
        if (before.Count != after.Count) return false;
        foreach (var entry in before)
        {
            object value;
            if (!after.TryGetValue(entry.Key, out value) || !Object.Equals(entry.Value, value)) return false;
        }
        return true;
    }

    internal void Select(WarpComputer computer)
    {
        if (computer == null || computer == selected) return;
        selected = computer;
        dashboard.SetFrame(null, "Checking second display…");
        Render();
        RefreshStatus();
    }

    internal static string PresetLabel(Json state)
    {
        string preset = WarpCli.Value(state, "resolution", "—");
        return preset == "retina_auto" ? "Match client" : preset;
    }

    internal void Change(WarpComputer computer, string command)
    {
        Json state = computer == null ? null : computer.State;
        switch (command)
        {
            case "privacy":
                Run(computer, "Updating privacy", command, WarpCli.Value(state, "privacy_mode") == "on" ? "off" : "on");
                break;
            case "monitors":
                Run(computer, "Updating displays", command, (WarpCli.Count(state) % 3 + 1).ToString());
                break;
            case "resolution":
                int current = Array.IndexOf(Presets, WarpCli.Value(state, "resolution"));
                Run(computer, "Updating resolution", command, Presets[(current + 1) % Presets.Length]);
                break;
            default:
                string setting = command == "swap-keys" ? "swap_keys" : command;
                Run(null, "Updating client preferences", command, Preference(setting) ? "off" : "on");
                break;
        }
    }

    internal void Run(WarpComputer computer, string progress, params string[] command)
    {
        if (!Ready) return;
        string name = command[0];
        busy = true;
        ++revision;
        Report(progress + "…");
        Render();
        Work(() => cli.Run(computer == null ? null : computer.Name, command), (output, error) => {
            if (IsDisposed || Disposing) return;
            busy = false;
            try
            {
                if (error != null) throw new InvalidOperationException(error.Message, error);
                string result = "Done";
                switch (name)
                {
                    case "enroll":
                        foreach (WarpComputer host in computers)
                        {
                            host.State = null;
                            host.OfflineReason = null;
                            host.Checked = DateTime.MinValue;
                        }
                        if (!LoadComputers()) return;
                        result = "Client enrolled";
                        break;
                    case "discover":
                        if (!LoadComputers()) return;
                        result = "Found " + WarpCli.Parse(output).Count + " computers";
                        break;
                    case "export-enroll":
                        Clipboard.SetText(output);
                        result = "Share code copied to the clipboard";
                        break;
                    case "yuv444":
                    case "swap-keys":
                        preferences = cli.Read("client.json");
                        result = "Client preferences saved";
                        break;
                    case "privacy":
                    case "resolution":
                    case "monitors":
                        // Display mutations return status without the selected route.
                        Json state = WarpCli.Parse(output);
                        if (computer.State != null)
                            foreach (string key in new[] { "host", "port", "route" })
                                if (computer.State.ContainsKey(key)) state[key] = computer.State[key];
                        computer.State = state;
                        computer.OfflineReason = null;
                        result = "Display settings updated";
                        break;
                    case "connect":
                        result = "Moonlight launched. Waiting for the host.";
                        break;
                    case "disconnect":
                        result = "Disconnect requested";
                        break;
                    case "clipboard":
                        result = command[1] == "push" ? "Clipboard sent" : "Clipboard received";
                        break;
                    case "restart":
                        result = "Host service restart requested";
                        break;
                }
                Report(result);
            }
            catch (Exception actionError) { Report(actionError.Message, true); }
            finally
            {
                if (computer != null) computer.Checked = DateTime.MinValue;
                Render();
                RefreshStatus();
            }
        });
    }

    private void RefreshStatus()
    {
        if (!Ready || checking || (!dashboard.Visible && !hud.Visible) || selected == null) return;
        DateTime now = DateTime.UtcNow;
        WarpComputer next = null;
        if ((now - selected.Checked).TotalSeconds >= 4) next = selected;
        else if (dashboard.Visible)
        {
            foreach (var computer in computers)
                if ((now - computer.Checked).TotalSeconds >= 10 && (next == null || computer.Checked < next.Checked))
                    next = computer;
        }
        if (next == null) return;
        WarpComputer host = next;
        int requestRevision = revision;
        checking = true;
        Work(() => WarpCli.Parse(cli.Run(host.Name, "status")), (state, error) => {
            checking = false;
            if (IsDisposed || Disposing || revision != requestRevision || !computers.Contains(host)) return;
            host.State = state;
            host.OfflineReason = error == null ? null : error.Message;
            host.Checked = DateTime.UtcNow;
            Render();
            RefreshPreview();
        });
    }

    private bool CanPreview(WarpComputer host)
    {
        return dashboard.Visible && host != null && host.Streaming &&
               WarpCli.Value(host.State, "app") == "Warp Desktop" && WarpCli.Count(host.State) >= 2;
    }

    private void RefreshPreview()
    {
        var host = selected;
        if (!CanPreview(host))
        {
            dashboard.SetFrame(null, host != null && host.OfflineReason != null
                ? "Host unavailable" : "Enable a second screen in Warp Desktop");
            return;
        }
        if (busy || fetching) return;
        Json state = host.State;
        int requestRevision = revision;
        fetching = true;
        Work(() => cli.DownloadFrame(state), (frame, error) => {
            fetching = false;
            if (IsDisposed || Disposing || host != selected || revision != requestRevision || !CanPreview(host))
            {
                if (frame != null) frame.Dispose();
                return;
            }
            dashboard.SetFrame(frame, error == null ? host.Name + " · Live" : error.Message);
        });
    }

    private void Render()
    {
        dashboard.Render();
        hud.Render();
        if (!CanPreview(selected)) RefreshPreview();
    }

    internal void Report(string text, bool error = false)
    {
        dashboard.Report(text, error);
        hud.Report(text, error);
    }

    internal void OpenDashboard()
    {
        hud.Hide();
        dashboard.Show();
        if (dashboard.WindowState == FormWindowState.Minimized) dashboard.WindowState = FormWindowState.Normal;
        dashboard.Activate();
        RefreshStatus();
    }

    private void ToggleHud()
    {
        if (hud.Visible) { hud.Hide(); return; }
        Rectangle area = Screen.FromRectangle(Bounds).WorkingArea;
        int x = Left < area.Left + area.Width / 2 ? Right + 8 : Left - hud.Width - 8;
        hud.Location = new Point(Math.Max(area.Left, Math.Min(x, area.Right - hud.Width)),
                                 Math.Max(area.Top, Math.Min(Top, area.Bottom - hud.Height)));
        hud.Show();
        hud.Activate();
        RefreshStatus();
    }

    protected override bool ShowWithoutActivation { get { return true; } }

    protected override void OnPaint(PaintEventArgs e)
    {
        base.OnPaint(e);
        e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
        using (var fill = new SolidBrush(WarpTheme.Accent))
        using (var font = new Font("Segoe UI", 13, FontStyle.Bold))
        {
            e.Graphics.FillEllipse(fill, 1, 1, Width - 2, Height - 2);
            TextRenderer.DrawText(e.Graphics, "W", font, ClientRectangle, WarpTheme.Background,
                TextFormatFlags.HorizontalCenter | TextFormatFlags.VerticalCenter);
        }
    }

    protected override void OnSizeChanged(EventArgs e)
    {
        base.OnSizeChanged(e);
        if (Width < 2 || Height < 2) return;
        using (var shape = new GraphicsPath())
        {
            shape.AddEllipse(ClientRectangle);
            Region previous = Region;
            Region = new Region(shape);
            if (previous != null) previous.Dispose();
        }
    }

    protected override void OnMouseDown(MouseEventArgs e)
    {
        base.OnMouseDown(e);
        if (e.Button != MouseButtons.Left) return;
        dragStart = Cursor.Position;
        windowStart = Location;
        dragged = false;
        Capture = true;
    }

    protected override void OnMouseMove(MouseEventArgs e)
    {
        base.OnMouseMove(e);
        if (!Capture || e.Button != MouseButtons.Left) return;
        Point point = Cursor.Position;
        int dx = point.X - dragStart.X, dy = point.Y - dragStart.Y;
        dragged |= Math.Abs(dx) + Math.Abs(dy) > 4;
        if (dragged)
        {
            hud.Hide();
            Location = new Point(windowStart.X + dx, windowStart.Y + dy);
        }
    }

    protected override void OnMouseUp(MouseEventArgs e)
    {
        base.OnMouseUp(e);
        if (e.Button == MouseButtons.Right) { ToggleHud(); return; }
        if (e.Button != MouseButtons.Left) return;
        Capture = false;
        if (!dragged) { ToggleHud(); return; }
        Rectangle area = Screen.FromRectangle(Bounds).WorkingArea;
        Left = Left + Width / 2 < area.Left + area.Width / 2 ? area.Left : area.Right - Width;
        Top = Math.Max(area.Top, Math.Min(Top, area.Bottom - Height));
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        timer.Dispose();
        tray.Dispose();
        hud.Dispose();
        dashboard.Dispose();
        base.OnFormClosed(e);
    }
}


internal sealed class ApolloWarpDashboard : Form
{
    private readonly ApolloWarpWinOverlay app;
    private readonly FlowLayoutPanel computerList = new FlowLayoutPanel {
        Dock = DockStyle.Fill, AutoScroll = true, FlowDirection = FlowDirection.TopDown,
        WrapContents = false, BackColor = WarpTheme.Background, Padding = new Padding(8)
    };
    private readonly TextBox enrollBox = new TextBox {
        Dock = DockStyle.Fill, BackColor = WarpTheme.Control, ForeColor = WarpTheme.Text,
        BorderStyle = BorderStyle.FixedSingle
    };
    private readonly PictureBox previewBox = new PictureBox {
        Dock = DockStyle.Fill, BackColor = Color.Black, SizeMode = PictureBoxSizeMode.Zoom
    };
    private readonly Label previewStatus = WarpTheme.Label("Enable a second screen in Warp Desktop");
    private readonly Label notice = WarpTheme.Notice();
    private Button yuvBtn, swapBtn;

    internal ApolloWarpDashboard(ApolloWarpWinOverlay owner)
    {
        app = owner;
        WarpTheme.Style(this);
        Text = "ApolloWarp — Parsec Desktop";
        StartPosition = FormStartPosition.CenterScreen;
        ClientSize = new Size(920, 580);
        MinimumSize = new Size(780, 480);

        var root = WarpTheme.Rows(52, 42, -1, 34);
        var header = WarpTheme.Columns(-1, 140, 140);
        header.Padding = new Padding(12, 8, 12, 4);
        header.Controls.Add(WarpTheme.Label("⚡ ApolloWarp · Computers", false, true), 0, 0);
        header.Controls.Add(WarpTheme.Button("🔍 Scan Network", () => app.Run(null, "Scanning network", "discover", "--save"), WarpTheme.Accent), 1, 0);
        header.Controls.Add(WarpTheme.Button("🔑 Copy Share Code", () => app.Run(null, "Exporting share code", "export-enroll")), 2, 0);

        var enrollBar = WarpTheme.Columns(130, -1, 120);
        enrollBar.Padding = new Padding(12, 4, 12, 4);
        enrollBar.Controls.Add(WarpTheme.Label("Enroll warp:// code:"), 0, 0);
        enrollBar.Controls.Add(enrollBox, 1, 0);
        enrollBar.Controls.Add(WarpTheme.Button("Enroll Client", () => {
            string code = enrollBox.Text.Trim();
            if (code.Length > 0) app.Run(null, "Enrolling client", "enroll", code);
        }), 2, 0);

        var body = WarpTheme.Columns(-1, 310);
        body.Padding = new Padding(8);
        body.Controls.Add(computerList, 0, 0);

        var side = WarpTheme.Rows(180, -1);
        var clientCard = WarpTheme.Rows(30, 38, 38, 38, 34);
        clientCard.BackColor = WarpTheme.Card;
        clientCard.Padding = new Padding(10);
        clientCard.Controls.Add(WarpTheme.Label("Client & Clipboard", true), 0, 0);
        yuvBtn = WarpTheme.Button("YUV 4:4:4: ON", () => app.Change(null, "yuv444"));
        swapBtn = WarpTheme.Button("Cmd ⇄ Ctrl: ON", () => app.Change(null, "swap-keys"));
        clientCard.Controls.Add(yuvBtn, 0, 1);
        clientCard.Controls.Add(swapBtn, 0, 2);
        var clipRow = WarpTheme.Columns(-1, -1);
        clipRow.Controls.Add(WarpTheme.Button("📤 Push Clip", () => {
            if (app.Selected != null) app.Run(app.Selected, "Pushing clipboard", "clipboard", "push");
        }), 0, 0);
        clipRow.Controls.Add(WarpTheme.Button("📥 Pull Clip", () => {
            if (app.Selected != null) app.Run(app.Selected, "Pulling clipboard", "clipboard", "pull");
        }), 1, 0);
        clientCard.Controls.Add(clipRow, 0, 3);
        clientCard.Controls.Add(WarpTheme.Button("🔄 Restart Host Stream Service", () => {
            if (app.Selected != null) app.Run(app.Selected, "Restarting host service", "restart");
        }), 0, 4);

        var previewCard = WarpTheme.Rows(28, -1, 24);
        previewCard.BackColor = WarpTheme.Card;
        previewCard.Padding = new Padding(10);
        previewCard.Controls.Add(WarpTheme.Label("Secondary Virtual Display", true), 0, 0);
        previewCard.Controls.Add(previewBox, 0, 1);
        previewCard.Controls.Add(previewStatus, 0, 2);

        side.Controls.Add(clientCard, 0, 0);
        side.Controls.Add(previewCard, 0, 1);
        body.Controls.Add(side, 1, 0);

        root.Controls.Add(header, 0, 0);
        root.Controls.Add(enrollBar, 0, 1);
        root.Controls.Add(body, 0, 2);
        root.Controls.Add(notice, 0, 3);
        Controls.Add(root);
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        if (e.CloseReason == CloseReason.UserClosing) { e.Cancel = true; Hide(); return; }
        base.OnFormClosing(e);
    }

    internal void BuildComputers() { Render(); }

    internal void Render()
    {
        yuvBtn.Text = "🎨 YUV 4:4:4 Crisp Text: " + (app.Preference("yuv444") ? "ON" : "OFF");
        swapBtn.Text = "⌨ Cmd ⇄ Ctrl Mapping: " + (app.Preference("swap_keys") ? "ON" : "OFF");
        computerList.SuspendLayout();
        computerList.Controls.Clear();
        foreach (var host in app.Computers)
        {
            WarpComputer item = host;
            var card = WarpTheme.Rows(32, 36);
            card.Width = 550;
            card.Height = 84;
            card.BackColor = item == app.Selected ? Color.FromArgb(30, 39, 54) : WarpTheme.Card;
            card.Margin = new Padding(4);
            card.Padding = new Padding(8);
            var top = WarpTheme.Columns(-1, 130, 110, 110);
            string sub = WarpCli.Value(item.Metadata, "os", "host") + " · " + WarpCli.Value(item.Metadata, "gpu", "GPU");
            top.Controls.Add(WarpTheme.Label(item.Name + "  (" + sub + ")", true), 0, 0);
            top.Controls.Add(WarpTheme.Label(item.Status), 1, 0);
            top.Controls.Add(WarpTheme.Button("Connect", () => {
                app.Select(item);
                app.Run(item, "Connecting to " + item.Name, "connect");
            }, WarpTheme.Accent), 2, 0);
            top.Controls.Add(WarpTheme.Button("Disconnect", () => app.Run(item, "Disconnecting " + item.Name, "disconnect")), 3, 0);

            var bottom = WarpTheme.Columns(-1, -1, -1);
            string priv = WarpCli.Value(item.State, "privacy_mode", "off");
            int mons = Math.Max(1, WarpCli.Count(item.State));
            bottom.Controls.Add(WarpTheme.Button("🕶 Privacy: " + priv.ToUpperInvariant(), () => app.Change(item, "privacy")), 0, 0);
            bottom.Controls.Add(WarpTheme.Button("🖥 Screens: " + mons, () => app.Change(item, "monitors")), 1, 0);
            bottom.Controls.Add(WarpTheme.Button("📐 " + ApolloWarpWinOverlay.PresetLabel(item.State), () => app.Change(item, "resolution")), 2, 0);
            card.Controls.Add(top, 0, 0);
            card.Controls.Add(bottom, 0, 1);
            computerList.Controls.Add(card);
        }
        computerList.ResumeLayout();
    }

    internal void SetFrame(Image frame, string caption)
    {
        if (previewBox.Image != null) previewBox.Image.Dispose();
        previewBox.Image = frame;
        previewStatus.Text = caption;
    }

    internal void Report(string text, bool error)
    {
        notice.Text = text;
        notice.ForeColor = error ? WarpTheme.Danger : WarpTheme.Muted;
    }
}

internal sealed class HudPanel : Form
{
    private readonly ApolloWarpWinOverlay app;
    private readonly ComboBox hostBox = new ComboBox {
        Dock = DockStyle.Fill, DropDownStyle = ComboBoxStyle.DropDownList,
        BackColor = WarpTheme.Control, ForeColor = WarpTheme.Text, FlatStyle = FlatStyle.Flat
    };
    private readonly Label notice = WarpTheme.Notice();
    private Button privBtn, monBtn, resBtn, yuvBtn;

    internal HudPanel(ApolloWarpWinOverlay owner)
    {
        app = owner;
        WarpTheme.Style(this);
        FormBorderStyle = FormBorderStyle.None;
        StartPosition = FormStartPosition.Manual;
        ClientSize = new Size(320, 340);
        TopMost = true;
        ShowInTaskbar = false;
        BackColor = WarpTheme.Card;

        var root = WarpTheme.Rows(38, 36, 42, 42, 42, 42, 32);
        root.Padding = new Padding(10);
        var top = WarpTheme.Columns(-1, 110);
        top.Controls.Add(WarpTheme.Label("⚡ In-Stream HUD", true), 0, 0);
        top.Controls.Add(WarpTheme.Button("Dashboard", () => app.OpenDashboard()), 1, 0);
        hostBox.SelectedIndexChanged += delegate {
            int idx = hostBox.SelectedIndex;
            if (idx >= 0 && idx < app.Computers.Count) app.Select(app.Computers[idx]);
        };
        var row1 = WarpTheme.Columns(-1, -1);
        privBtn = WarpTheme.Button("🕶 Privacy", () => app.Change(app.Selected, "privacy"));
        monBtn = WarpTheme.Button("🖥 Screens", () => app.Change(app.Selected, "monitors"));
        row1.Controls.Add(privBtn, 0, 0);
        row1.Controls.Add(monBtn, 1, 0);

        var row2 = WarpTheme.Columns(-1, -1);
        resBtn = WarpTheme.Button("📐 Resolution", () => app.Change(app.Selected, "resolution"));
        yuvBtn = WarpTheme.Button("🎨 YUV 4:4:4", () => app.Change(null, "yuv444"));
        row2.Controls.Add(resBtn, 0, 0);
        row2.Controls.Add(yuvBtn, 1, 0);

        var row3 = WarpTheme.Columns(-1, -1);
        row3.Controls.Add(WarpTheme.Button("📤 Push Clip", () => {
            if (app.Selected != null) app.Run(app.Selected, "Pushing clipboard", "clipboard", "push");
        }), 0, 0);
        row3.Controls.Add(WarpTheme.Button("📥 Pull Clip", () => {
            if (app.Selected != null) app.Run(app.Selected, "Pulling clipboard", "clipboard", "pull");
        }), 1, 0);

        var row4 = WarpTheme.Columns(-1, -1);
        row4.Controls.Add(WarpTheme.Button("Connect", () => {
            if (app.Selected != null) app.Run(app.Selected, "Connecting", "connect");
        }, WarpTheme.Accent), 0, 0);
        row4.Controls.Add(WarpTheme.Button("Disconnect", () => {
            if (app.Selected != null) app.Run(app.Selected, "Disconnecting", "disconnect");
        }), 1, 0);

        root.Controls.Add(top, 0, 0);
        root.Controls.Add(hostBox, 0, 1);
        root.Controls.Add(row1, 0, 2);
        root.Controls.Add(row2, 0, 3);
        root.Controls.Add(row3, 0, 4);
        root.Controls.Add(row4, 0, 5);
        root.Controls.Add(notice, 0, 6);
        Controls.Add(root);
    }

    internal void BuildComputers()
    {
        hostBox.Items.Clear();
        foreach (var host in app.Computers) hostBox.Items.Add(host.Name + " (" + host.Status + ")");
        if (app.Selected != null) hostBox.SelectedIndex = app.Computers.IndexOf(app.Selected);
    }

    internal void Render()
    {
        var host = app.Selected;
        Json state = host == null ? null : host.State;
        privBtn.Text = "🕶 Privacy: " + WarpCli.Value(state, "privacy_mode", "off").ToUpperInvariant();
        monBtn.Text = "🖥 Screens: " + Math.Max(1, WarpCli.Count(state));
        resBtn.Text = "📐 " + ApolloWarpWinOverlay.PresetLabel(state);
        yuvBtn.Text = "🎨 4:4:4: " + (app.Preference("yuv444") ? "ON" : "OFF");
    }

    internal void Report(string text, bool error)
    {
        notice.Text = text;
        notice.ForeColor = error ? WarpTheme.Danger : WarpTheme.Muted;
    }
}
