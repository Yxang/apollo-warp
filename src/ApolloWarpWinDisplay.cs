// Compile with the .NET Framework csc.exe in a Windows desktop session.
using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;
using Microsoft.Win32.SafeHandles;

internal static class ApolloWarpWinDisplay
{
    const uint Position = 0x20, Width = 0x80000, Height = 0x100000, Hz = 0x400000;
    const uint UpdateRegistry = 1, SetPrimary = 0x10, NoReset = 0x10000000;
    const uint Active = 1, Primary = 4, MirroringDriver = 8;
    const int Current = -1;
    static readonly Guid SudoInterface = new Guid("e5bcc234-1e0c-418a-a0d4-ef8b7501414d");
    static readonly Guid[] ExtraIds = {
        new Guid("5b7cc0b3-bbb6-4a9d-a376-648fc29e79aa"),
        new Guid("5b7cc0b3-bbb6-4a9d-a376-648fc29e79ab")
    };

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Device
    {
        public uint Size;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Description;
        public uint Flags;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Id;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 128)] public string Key;

        public bool Virtual
        {
            get
            {
                return (Description + " " + Id).IndexOf("Sudo", StringComparison.OrdinalIgnoreCase) >= 0;
            }
        }
    }

    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    struct Mode
    {
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string Name;
        public ushort SpecVersion, DriverVersion, Size, DriverExtra;
        public uint Fields;
        public int X, Y;
        public uint Orientation, FixedOutput;
        public short Color, Duplex, YResolution, TTOption, Collate;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string FormName;
        public ushort LogPixels;
        public uint BitsPerPixel, Width, Height, DisplayFlags, Frequency;
        public uint ICMMethod, ICMIntent, MediaType, DitherType, Reserved1, Reserved2, PanWidth, PanHeight;
    }

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool EnumDisplayDevices(string name, uint index, ref Device device, uint flags);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern bool EnumDisplaySettings(string name, int index, ref Mode mode);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int ChangeDisplaySettingsEx(string name, ref Mode mode, IntPtr window, uint flags, IntPtr param);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    static extern int ChangeDisplaySettingsEx(string name, IntPtr mode, IntPtr window, uint flags, IntPtr param);
    [DllImport("user32.dll")]
    static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")]
    static extern IntPtr SendMessageTimeout(IntPtr window, uint message, IntPtr wparam, IntPtr lparam,
                                             uint flags, uint milliseconds, out IntPtr result);

    [StructLayout(LayoutKind.Sequential)]
    struct DeviceInterface
    {
        public int Size;
        public Guid ClassGuid;
        public uint Flags;
        public IntPtr Reserved;
    }

    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern IntPtr SetupDiGetClassDevs(ref Guid guid, string enumerator, IntPtr parent, uint flags);
    [DllImport("setupapi.dll", SetLastError = true)]
    static extern bool SetupDiEnumDeviceInterfaces(IntPtr set, IntPtr device, ref Guid guid, uint index,
                                                    ref DeviceInterface data);
    [DllImport("setupapi.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern bool SetupDiGetDeviceInterfaceDetail(IntPtr set, ref DeviceInterface data,
        IntPtr detail, uint size, out uint needed, IntPtr device);
    [DllImport("setupapi.dll")]
    static extern bool SetupDiDestroyDeviceInfoList(IntPtr set);
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    static extern SafeFileHandle CreateFile(string path, uint access, uint share, IntPtr security,
                                             uint disposition, uint flags, IntPtr template);
    [DllImport("kernel32.dll", SetLastError = true)]
    static extern bool DeviceIoControl(SafeFileHandle file, uint code, byte[] input, int inSize,
                                      byte[] output, int outSize, out int used, IntPtr overlapped);

    static List<Device> Devices()
    {
        var result = new List<Device>();
        for (uint index = 0; ; index++)
        {
            var device = new Device { Size = (uint)Marshal.SizeOf(typeof(Device)) };
            if (!EnumDisplayDevices(null, index, ref device, 0))
                break;
            if ((device.Flags & (Active | MirroringDriver)) == Active)
                result.Add(device);
        }
        return result;
    }

    static Mode DisplayMode(string name)
    {
        var mode = new Mode { Size = (ushort)Marshal.SizeOf(typeof(Mode)) };
        if (!EnumDisplaySettings(name, Current, ref mode))
            throw new InvalidOperationException("No active Windows display mode for " + name);
        return mode;
    }

    static void Stage(string display, Mode mode, bool primary)
    {
        uint flags = UpdateRegistry | NoReset | (primary ? SetPrimary : 0);
        Check(ChangeDisplaySettingsEx(display, ref mode, IntPtr.Zero, flags, IntPtr.Zero), display);
    }

    static void Apply()
    {
        Check(ChangeDisplaySettingsEx(null, IntPtr.Zero, IntPtr.Zero, 0, IntPtr.Zero), "topology");
    }

    static void Check(int result, string display)
    {
        if (result != 0)
            throw new InvalidOperationException("Windows rejected the display mode for " + display + " (" + result + ")");
    }

    static void PrivacyOff(string path)
    {
        if (!File.Exists(path))
            return;
        var virtualName = "";
        foreach (string line in File.ReadAllLines(path))
        {
            string[] fields = line.Split('|');
            if (fields[0] == "virtual")
            {
                virtualName = fields[1];
                if (!Devices().Any(d => d.Name == virtualName && d.Virtual))
                    continue;
            }
            string display = fields[1];
            var mode = new Mode { Size = (ushort)Marshal.SizeOf(typeof(Mode)),
                                  Fields = Position | Width | Height | Hz };
            mode.X = int.Parse(fields[2], CultureInfo.InvariantCulture);
            mode.Y = int.Parse(fields[3], CultureInfo.InvariantCulture);
            mode.Width = uint.Parse(fields[4], CultureInfo.InvariantCulture);
            mode.Height = uint.Parse(fields[5], CultureInfo.InvariantCulture);
            mode.Frequency = uint.Parse(fields[6], CultureInfo.InvariantCulture);
            if (fields[0] == "virtual")
                mode.Fields = Position;
            Stage(display, mode, fields[7] == "1");
        }
        Apply();
        IntPtr ignored;
        // Wake monitors after restoring the topology. Broadcast is never used
        // to implement privacy because remote input can wake a sleeping panel.
        SendMessageTimeout(new IntPtr(0xffff), 0x0112, new IntPtr(0xf170), new IntPtr(-1), 2, 100, out ignored);
        File.Delete(path);
    }

    static string SavedMode(Device device)
    {
        Mode mode = DisplayMode(device.Name);
        return string.Join("|", (device.Virtual ? "virtual" : "physical"), device.Name,
            mode.X.ToString(CultureInfo.InvariantCulture), mode.Y.ToString(CultureInfo.InvariantCulture),
            mode.Width.ToString(CultureInfo.InvariantCulture), mode.Height.ToString(CultureInfo.InvariantCulture),
            mode.Frequency.ToString(CultureInfo.InvariantCulture), (device.Flags & Primary) != 0 ? "1" : "0");
    }

    static void PrivacyOn(string path)
    {
        if (File.Exists(path))
            return;
        List<Device> devices = Devices();
        var physical = devices.Where(d => !d.Virtual).ToList();
        var target = devices.FirstOrDefault(d => d.Virtual && (d.Flags & Primary) != 0);
        if (target.Name == null)
            target = devices.FirstOrDefault(d => d.Virtual);
        if (target.Name == null)
            throw new InvalidOperationException("SudoVDA must have an active display before enabling privacy");
        if (physical.Count == 0)
            return;

        SaveFile(path, devices.Select(SavedMode));
        try
        {
            var mode = DisplayMode(target.Name);
            int x = mode.X, y = mode.Y;
            mode.Fields = Position;
            mode.X = mode.Y = 0;
            Stage(target.Name, mode, true);
            foreach (var extra in devices.Where(d => d.Virtual && d.Name != target.Name))
            {
                mode = DisplayMode(extra.Name);
                mode.Fields = Position;
                mode.X -= x;
                mode.Y -= y;
                Stage(extra.Name, mode, false);
            }
            foreach (var device in physical)
            {
                mode = DisplayMode(device.Name);
                mode.Fields = Position | Width | Height;
                mode.Width = mode.Height = 0;
                Stage(device.Name, mode, false);
            }
            Apply();
            if (Devices().Any(d => !d.Virtual))
                throw new InvalidOperationException("Windows left a physical display active");
        }
        catch
        {
            PrivacyOff(path);
            throw;
        }
    }

    static void SaveFile(string path, IEnumerable<string> lines)
    {
        string temp = path + ".tmp";
        File.WriteAllLines(temp, lines);
        if (File.Exists(path))
            File.Replace(temp, path, null);
        else
            File.Move(temp, path);
    }

    static void Resolution(uint width, uint height, uint fps)
    {
        var devices = Devices().Where(d => d.Virtual).ToList();
        if (devices.Count == 0)
            throw new InvalidOperationException("No active SudoVDA display");
        // Apply to the primary stream. Side displays keep their own mode and placement.
        var main = devices.OrderByDescending(d => (d.Flags & Primary) != 0).First();
        Mode mode = DisplayMode(main.Name);
        mode.Fields = Width | Height | Hz;
        mode.Width = width;
        mode.Height = height;
        mode.Frequency = fps;
        Check(ChangeDisplaySettingsEx(main.Name, ref mode, IntPtr.Zero, 2, IntPtr.Zero), main.Name);
        Check(ChangeDisplaySettingsEx(main.Name, ref mode, IntPtr.Zero, UpdateRegistry, IntPtr.Zero), main.Name);
    }

    static SafeFileHandle OpenSudo()
    {
        Guid guid = SudoInterface;
        IntPtr set = SetupDiGetClassDevs(ref guid, null, IntPtr.Zero, 0x12);
        if (set == new IntPtr(-1))
            throw new Win32Exception();
        try
        {
            for (uint index = 0; ; index++)
            {
                var data = new DeviceInterface { Size = Marshal.SizeOf(typeof(DeviceInterface)) };
                if (!SetupDiEnumDeviceInterfaces(set, IntPtr.Zero, ref guid, index, ref data))
                    break;
                uint size;
                SetupDiGetDeviceInterfaceDetail(set, ref data, IntPtr.Zero, 0, out size, IntPtr.Zero);
                if (size < 8)
                    continue;
                IntPtr detail = Marshal.AllocHGlobal(checked((int)size));
                try
                {
                    Marshal.WriteInt32(detail, IntPtr.Size == 8 ? 8 : 6);
                    if (!SetupDiGetDeviceInterfaceDetail(set, ref data, detail, size, out size, IntPtr.Zero))
                        continue;
                    string path = Marshal.PtrToStringUni(IntPtr.Add(detail, 4));
                    var handle = CreateFile(path, 0xc0000000, 3, IntPtr.Zero, 3, 0x80, IntPtr.Zero);
                    if (!handle.IsInvalid)
                        return handle;
                    handle.Dispose();
                }
                finally { Marshal.FreeHGlobal(detail); }
            }
            throw new InvalidOperationException("SudoVDA device unavailable in this Windows session");
        }
        finally { SetupDiDestroyDeviceInfoList(set); }
    }

    static void DriverCall(SafeFileHandle device, uint operation, byte[] input, int outputSize)
    {
        int used;
        byte[] output = new byte[outputSize];
        uint code = (0x22u << 16) | (operation << 2);
        if (!DeviceIoControl(device, code, input, input.Length, output, output.Length, out used, IntPtr.Zero))
            throw new Win32Exception();
    }

    static string AddMonitor(SafeFileHandle device, int slot, uint width, uint height, uint fps)
    {
        var before = Devices().Select(d => d.Name).ToList();
        using (var stream = new MemoryStream())
        using (var writer = new BinaryWriter(stream))
        {
            writer.Write(width);
            writer.Write(height);
            writer.Write(checked(fps * 1000));
            writer.Write(ExtraIds[slot].ToByteArray());
            var label = new byte[14];
            Encoding.ASCII.GetBytes("Warp Side " + (slot + 2)).CopyTo(label, 0);
            writer.Write(label);
            writer.Write(label);
            DriverCall(device, 0x800, stream.ToArray(), 12);
        }
        try
        {
            for (int attempt = 0; attempt < 30; attempt++)
            {
                var added = Devices().FirstOrDefault(d => d.Virtual && !before.Contains(d.Name));
                if (added.Name != null)
                    return added.Name;
                Thread.Sleep(70);
            }
            throw new InvalidOperationException("Windows did not extend onto the new SudoVDA display");
        }
        catch
        {
            DriverCall(device, 0x801, ExtraIds[slot].ToByteArray(), 0);
            throw;
        }
    }

    static void Monitors(int old, int count, uint width, uint height, uint fps, string path)
    {
        var slots = File.Exists(path) ? File.ReadAllLines(path).ToList() : new List<string>();
        if (slots.Count != old - 1 || count < 1 || count > 3)
            throw new InvalidOperationException("Windows side display journal is out of sync");
        using (var device = OpenSudo())
        {
            var original = new List<string>(slots);
            try
            {
                while (slots.Count < count - 1)
                    slots.Add(AddMonitor(device, slots.Count, width, height, fps));
                while (slots.Count > count - 1)
                {
                    DriverCall(device, 0x801, ExtraIds[slots.Count - 1].ToByteArray(), 0);
                    slots.RemoveAt(slots.Count - 1);
                }
                SaveFile(path, slots);
            }
            catch
            {
                while (slots.Count > original.Count)
                {
                    DriverCall(device, 0x801, ExtraIds[slots.Count - 1].ToByteArray(), 0);
                    slots.RemoveAt(slots.Count - 1);
                }
                while (slots.Count < original.Count)
                    slots.Add(AddMonitor(device, slots.Count, width, height, fps));
                SaveFile(path, slots);
                throw;
            }
        }
    }

    static void Cleanup(string path)
    {
        if (!File.Exists(path))
            return;
        var slots = File.ReadAllLines(path);
        if (slots.Length > 0 && Devices().Any(d => d.Virtual && slots.Contains(d.Name)))
        {
            using (var device = OpenSudo())
                for (int index = slots.Length - 1; index >= 0; index--)
                    if (Devices().Any(d => d.Virtual && d.Name == slots[index]))
                        DriverCall(device, 0x801, ExtraIds[index].ToByteArray(), 0);
        }
        File.Delete(path);
    }

    static void Capture(int slot, string path)
    {
        string[] displays = File.ReadAllLines(path);
        if (slot < 2 || slot - 2 >= displays.Length)
            throw new InvalidOperationException("The requested side display is unavailable");
        string name = displays[slot - 2];
        if (!Devices().Any(d => d.Virtual && d.Name == name))
            throw new InvalidOperationException("The requested SudoVDA display is unavailable");
        Mode mode = DisplayMode(name);
        int width = checked((int)mode.Width), height = checked((int)mode.Height);
        var region = new Rectangle(mode.X, mode.Y, width, height);
        if (Devices().Where(d => !d.Virtual).Select(d => DisplayMode(d.Name)).Any(
            d => region.IntersectsWith(new Rectangle(d.X, d.Y, (int)d.Width, (int)d.Height))))
            throw new InvalidOperationException("The side display overlaps a physical display");
        double scale = Math.Min(1, 1280.0 / Math.Max(width, height));
        using (var source = new Bitmap(width, height, PixelFormat.Format24bppRgb))
        using (var dest = new Bitmap((int)(scale * width), (int)(scale * height), PixelFormat.Format24bppRgb))
        {
            using (Graphics screen = Graphics.FromImage(source))
                screen.CopyFromScreen(mode.X, mode.Y, 0, 0, source.Size);
            var verified = DisplayMode(name);
            if (verified.X != mode.X || verified.Y != mode.Y || verified.Width != mode.Width ||
                verified.Height != mode.Height || !Devices().Any(d => d.Virtual && d.Name == name))
                throw new InvalidOperationException("Display topology changed while capturing");
            using (Graphics scaled = Graphics.FromImage(dest))
                scaled.DrawImage(source, new Rectangle(Point.Empty, dest.Size));
            using (Stream result = Console.OpenStandardOutput())
                dest.Save(result, ImageFormat.Jpeg);
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        SetProcessDPIAware();
        Console.InputEncoding = Console.OutputEncoding = new UTF8Encoding(false);
        try
        {
            if (args.Length == 0)
                throw new ArgumentException("Expected a display command");
            switch (args[0])
            {
                case "privacy":
                    if (args[1] == "on") PrivacyOn(args[2]);
                    else if (args[1] == "off") PrivacyOff(args[2]);
                    else throw new ArgumentException("Expected privacy on or off");
                    break;
                case "resolution":
                    Resolution(uint.Parse(args[1]), uint.Parse(args[2]), uint.Parse(args[3]));
                    break;
                case "monitors":
                    Monitors(int.Parse(args[1]), int.Parse(args[2]),
                        uint.Parse(args[3]), uint.Parse(args[4]), uint.Parse(args[5]), args[6]);
                    break;
                case "cleanup":
                    Cleanup(args[1]);
                    break;
                case "capture":
                    Capture(int.Parse(args[1]), args[2]);
                    break;
                case "clipboard":
                    if (args[1] == "pull") Console.Write(Clipboard.GetText(TextDataFormat.UnicodeText));
                    else
                    {
                        string text = Console.In.ReadToEnd();
                        if (text.Length == 0) Clipboard.Clear();
                        else Clipboard.SetText(text, TextDataFormat.UnicodeText);
                    }
                    break;
                case "repair-extend":
                    using (Process process = Process.Start(Path.Combine(Environment.SystemDirectory, "DisplaySwitch.exe"), "/extend"))
                        process.WaitForExit();
                    break;
                case "monitor-power-off":
                    IntPtr ignored;
                    SendMessageTimeout(new IntPtr(0xffff), 0x0112, new IntPtr(0xf170), new IntPtr(2), 2, 100, out ignored);
                    break;
                default:
                    throw new ArgumentException("Unknown display command");
            }
            return 0;
        }
        catch (Exception error)
        {
            Console.Error.WriteLine(error.Message);
            return 1;
        }
    }
}
