// Compiled by Windows PowerShell only on an ephemeral interactive runner.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Windows.Forms;

public static class WindowsDesktop
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Rect { public int Left, Top, Right, Bottom; }

    [DllImport("user32.dll")] static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll")] static extern IntPtr SetThreadDpiAwarenessContext(IntPtr context);
    [DllImport("user32.dll")] static extern bool GetClientRect(IntPtr window, out Rect rect);
    [DllImport("user32.dll")] static extern bool ClientToScreen(IntPtr window, ref Point point);
    [DllImport("user32.dll")] static extern uint GetDpiForWindow(IntPtr window);
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr window, uint flags);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint pid);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern int GetClassName(IntPtr window, StringBuilder buffer, int capacity);
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr window);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] public static extern bool IsWindow(IntPtr window);
    [DllImport("user32.dll")] static extern bool SetWindowPos(IntPtr window, IntPtr after, int x, int y, int cx, int cy, uint flags);
    [DllImport("dwmapi.dll")] static extern int DwmGetWindowAttribute(IntPtr window, uint attribute, out int value, int size);
    [DllImport("wtsapi32.dll")] static extern bool WTSQuerySessionInformation(IntPtr server, int session, int field, out IntPtr buffer, out int length);
    [DllImport("wtsapi32.dll")] static extern void WTSFreeMemory(IntPtr buffer);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool OpenProcessToken(IntPtr process, uint access, out IntPtr handle);
    [DllImport("advapi32.dll", SetLastError = true)] static extern bool GetTokenInformation(IntPtr handle, int field, IntPtr buffer, int size, out int written);
    [DllImport("advapi32.dll", EntryPoint = "GetTokenInformation", ExactSpelling = true, SetLastError = true)]
    static extern bool GetTokenDword(IntPtr handle, int field, out uint value, int size, out int written);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);

    private const int TokenCapacity = 65536;

    private static string Number(string prefix, int value)
    {
        return prefix + unchecked((uint)value).ToString(System.Globalization.CultureInfo.InvariantCulture);
    }

    private static string ReadSid(IntPtr data, int length, int offset)
    {
        IntPtr sid = Marshal.ReadIntPtr(data, offset);
        long start = sid.ToInt64() - data.ToInt64();
        if (start < 0 || start > length - 8 || Marshal.ReadByte(sid) != 1 ||
            Marshal.ReadByte(sid, 1) > 15 || start + 8 + 4 * Marshal.ReadByte(sid, 1) > length)
            throw new InvalidOperationException("Cannot read the test process privilege level");
        return new System.Security.Principal.SecurityIdentifier(sid).Value;
    }

    private static string GroupStatus(IntPtr data, int length)
    {
        // TOKEN_GROUPS aligns its first SID_AND_ATTRIBUTES to a pointer.
        int count = Marshal.ReadInt32(data);
        int stride = 2 * IntPtr.Size;
        if (count < 1 || count > (length - IntPtr.Size) / stride)
            return "unknown";
        bool users = false;
        for (int i = 0; i < count; ++i) {
            int offset = IntPtr.Size + i * stride;
            string sid = ReadSid(data, length, offset);
            if (sid == "S-1-5-32-544") return "admin"; // Includes disabled and deny-only membership.
            if (sid != "S-1-5-32-545") continue;
            int attributes = Marshal.ReadInt32(data, offset + IntPtr.Size);
            // Require SE_GROUP_ENABLED and exclude SE_GROUP_USE_FOR_DENY_ONLY.
            if (users || (attributes & 0x14) != 0x04) return "disabled";
            users = true;
        }
        return users ? "standard" : "missing";
    }

    private static int ReadInformation(IntPtr handle, int field, IntPtr data, ref string observation)
    {
        int length;
        if (!GetTokenInformation(handle, field, data, TokenCapacity, out length)) {
            observation = Number("error", Marshal.GetLastWin32Error());
            throw new InvalidOperationException("Cannot read the test process privilege level");
        }
        if (length < IntPtr.Size + sizeof(uint) || length > TokenCapacity) {
            observation = Number("length", length);
            throw new InvalidOperationException("Cannot read the test process privilege level");
        }
        return length;
    }

    // Read all evidence from one primary token with TOKEN_QUERY only.
    public static void RequireStandard(Process process, string expectedSid)
    {
        IntPtr handle = IntPtr.Zero, data = IntPtr.Zero;
        string opened = "unknown", value = "unknown", type = "unknown";
        string level = "unknown", owner = "unknown", groups = "unknown";
        try {
            IntPtr token;
            if (!OpenProcessToken(process.Handle, 8, out token)) {
                opened = Number("error", Marshal.GetLastWin32Error());
                throw new InvalidOperationException("Cannot read the test process privilege level");
            }
            handle = token;
            opened = "ok";
            int length;
            uint elevation, kind;
            // TOKEN_ELEVATION contains one DWORD. Never interpret data from
            // a failed or short read as a successful privilege determination.
            if (!GetTokenDword(handle, 20, out elevation, sizeof(uint), out length)) {
                int error = Marshal.GetLastWin32Error();
                value = Number("error", error);
                throw new InvalidOperationException(error == 5 ? "Token elevation read denied" : "Token elevation query failed");
            }
            if (length != sizeof(uint)) {
                value = Number("length", length);
                throw new InvalidOperationException("Token elevation length mismatch");
            }
            value = elevation == 0 ? "zero" : "nonzero";
            if (!GetTokenDword(handle, 18, out kind, sizeof(uint), out length)) {
                type = Number("error", Marshal.GetLastWin32Error());
                throw new InvalidOperationException("A default, unsplit application token is required");
            }
            if (length != sizeof(uint)) {
                type = Number("length", length);
                throw new InvalidOperationException("A default, unsplit application token is required");
            }
            type = kind == 1 ? "default" : "other";
            data = Marshal.AllocHGlobal(TokenCapacity);
            length = ReadInformation(handle, 25, data, ref level);
            string integrity = ReadSid(data, length, 0);
            level = integrity == "S-1-16-8192" ? "medium" : "other";
            length = ReadInformation(handle, 1, data, ref owner);
            owner = ReadSid(data, length, 0) == expectedSid ? "match" : "other";
            length = ReadInformation(handle, 2, data, ref groups);
            groups = GroupStatus(data, length);
            if (owner != "match" || groups != "standard")
                throw new InvalidOperationException("Cannot read the test process privilege level");
            ValidateStandard(elevation, kind, integrity);
        } catch (InvalidOperationException failure) {
            failure.Data["TokenObservation"] = "open=" + opened + " elevation=" + value + " type=" + type +
                " integrity=" + level + " owner=" + owner + " groups=" + groups;
            throw;
        } finally {
            if (data != IntPtr.Zero) Marshal.FreeHGlobal(data);
            if (handle != IntPtr.Zero) CloseHandle(handle);
        }
    }

    private static void ValidateStandard(uint elevation, uint kind, string integrity)
    {
        // A default token alone cannot establish a standard-user context.
        if (elevation != 0) {
            if (kind == 1 && integrity == "S-1-16-8192")
                throw new InvalidOperationException("Nonzero elevation on a default medium token");
            throw new InvalidOperationException("Elevated application context");
        }
        if (kind != 1)
            throw new InvalidOperationException("A default, unsplit application token is required");
        if (integrity != "S-1-16-8192")
            throw new InvalidOperationException("A medium-integrity application context is required");
    }

    private static void RequireInput()
    {
        int session = Process.GetCurrentProcess().SessionId;
        IntPtr state;
        int length;
        if (session <= 0 || !Environment.UserInteractive ||
            !WTSQuerySessionInformation(IntPtr.Zero, session, 8, out state, out length))
            throw new InvalidOperationException("No interactive Windows session");
        try {
            if (length != 4 || Marshal.ReadInt32(state) != 0)
                throw new InvalidOperationException("Session is not WTSActive");
        } finally { WTSFreeMemory(state); }
        IntPtr desktop = OpenInputDesktop(0, false, 1);
        if (desktop == IntPtr.Zero) throw new InvalidOperationException("No input desktop");
        CloseDesktop(desktop);
    }

    // Capture the screen, never an off-screen rendering supplied by the app.
    private static Bitmap ReadScreen(Rectangle area)
    {
        Bitmap image = new Bitmap(area.Width, area.Height);
        using (Graphics g = Graphics.FromImage(image))
            g.CopyFromScreen(area.Location, Point.Empty, area.Size);
        return image;
    }

    public static void ProveDesktop()
    {
        RequireInput();
        if (SetThreadDpiAwarenessContext(new IntPtr(-4)) == IntPtr.Zero)
            throw new InvalidOperationException("No per-monitor screen coordinates");
        using (Form marker = new Form()) {
            marker.FormBorderStyle = FormBorderStyle.None;
            marker.StartPosition = FormStartPosition.Manual;
            marker.Bounds = new Rectangle(80, 80, 96, 96);
            marker.TopMost = true;
            marker.BackColor = Color.FromArgb(37, 113, 179);
            marker.Show();
            marker.Refresh();
            Application.DoEvents();
            Thread.Sleep(300);
            using (Bitmap shot = ReadScreen(marker.Bounds)) {
                if (shot.GetPixel(48, 48).ToArgb() != marker.BackColor.ToArgb() ||
                    WindowFromPoint(new Point(128, 128)) != marker.Handle)
                    throw new InvalidOperationException("Desktop color probe failed");
            }
            marker.Close();
        }
    }

    public static bool Owned(Process app, IntPtr window)
    {
        app.Refresh();
        uint pid;
        int cloaked;
        StringBuilder name = new StringBuilder(128);
        return !app.HasExited && window != IntPtr.Zero && app.MainWindowHandle == window &&
            app.SessionId == Process.GetCurrentProcess().SessionId &&
            GetWindowThreadProcessId(window, out pid) != 0 && pid == app.Id &&
            GetClassName(window, name, name.Capacity) > 0 && name.ToString() == "FLUTTER_RUNNER_WIN32_WINDOW" &&
            app.MainWindowTitle == "YueLink" && app.Responding && IsWindowVisible(window) &&
            !IsIconic(window) && DwmGetWindowAttribute(window, 14, out cloaked, 4) == 0 && cloaked == 0;
    }

    public static void Fit(Process app, IntPtr window)
    {
        Rectangle area = Screen.PrimaryScreen.WorkingArea;
        if (!Owned(app, window) ||
            !SetWindowPos(window, IntPtr.Zero, area.X + 12, area.Y + 12,
                Math.Min(1280, area.Width - 24), Math.Min(720, area.Height - 24), 0))
            throw new InvalidOperationException("Cannot fit the owned window on the display");
    }

    public sealed class Frame
    {
        public int widthDip, heightDip, colors, samples, nonModal;
        public string sha256;
    }

    private static Rectangle OwnedRegion(Process app, IntPtr window)
    {
        RequireInput();
        Rect rect;
        Point origin = Point.Empty;
        uint dpi = GetDpiForWindow(window);
        if (!Owned(app, window) || dpi == 0 || !GetClientRect(window, out rect) ||
            !ClientToScreen(window, ref origin))
            throw new InvalidOperationException("Window identity or geometry changed");
        Rectangle area = new Rectangle(origin, new Size(rect.Right, rect.Bottom));
        if (!Screen.PrimaryScreen.Bounds.Contains(area))
            throw new InvalidOperationException("Client area is not on the display");
        for (int y = 64; y < area.Height - 24; y += 4)
            for (int x = 24; x < area.Width - 24; x += 4)
                if (GetAncestor(WindowFromPoint(new Point(origin.X + x, origin.Y + y)), 2) != window)
                    throw new InvalidOperationException("The client area is obscured");
        return area;
    }

    public static Frame Sample(Process app, IntPtr window)
    {
        Rectangle area = OwnedRegion(app, window);
        uint dpi = GetDpiForWindow(window);
        if (dpi == 0) throw new InvalidOperationException("Missing window DPI");
        Frame frame = new Frame();
        frame.widthDip = (int)(area.Width * 96 / dpi);
        frame.heightDip = (int)(area.Height * 96 / dpi);
        if (frame.widthDip < 800 || frame.heightDip < 560 || !Screen.PrimaryScreen.Bounds.Contains(area))
            throw new InvalidOperationException("Window is undersized or off screen");
        Dictionary<int, int> counts = new Dictionary<int, int>();
        List<byte> colors = new List<byte>();
        int mode = 0;
        using (Bitmap screen = ReadScreen(area)) {
            if (OwnedRegion(app, window) != area || GetDpiForWindow(window) != dpi)
                throw new InvalidOperationException("Client geometry changed during capture");
            for (int y = 64; y < area.Height - 24; y += 4) {
                for (int x = 24; x < area.Width - 24; x += 4) {
                    Color pixel = screen.GetPixel(x, y);
                    int rgb = pixel.ToArgb() & 0xFFFFFF;
                    int previous;
                    counts.TryGetValue(rgb, out previous);
                    counts[rgb] = previous + 1;
                    mode = Math.Max(mode, previous + 1);
                    colors.Add(pixel.R);
                    colors.Add(pixel.G);
                    colors.Add(pixel.B);
                }
            }
        }
        frame.samples = colors.Count / 3;
        frame.nonModal = frame.samples - mode;
        frame.colors = counts.Count;
        using (SHA256 hash = SHA256.Create())
            frame.sha256 = BitConverter.ToString(hash.ComputeHash(colors.ToArray())).Replace("-", "").ToLowerInvariant();
        return frame;
    }
}
