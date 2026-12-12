// Only the hosted controller loads this helper. It can query the disposable
// logon's cache marker, never request changes to any application or service.
using System;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Text.RegularExpressions;

public sealed class WindowsCacheQuery
{
    // RM_PROCESS_INFO begins with a DWORD and a pair of DWORDs (FILETIME).
    // No application or service names leave the private interop buffer.
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode)]
    private struct Entry
    {
        public int Id;
        public uint Low, High;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 256)] public string App;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 64)] public string Service;
        public uint Kind, Status, Session, Restartable;
    }

    public sealed class Holder
    {
        public readonly int Id;
        public readonly long Stamp;
        public Holder(int id, long stamp) { Id = id; Stamp = stamp; }
    }

    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("rstrtmgr.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int RmStartSession(out uint handle, uint flags, StringBuilder key);

    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("rstrtmgr.dll", ExactSpelling = true, CharSet = CharSet.Unicode)]
    private static extern int RmRegisterResources(uint handle, uint fileCount,
        string[] names, uint apps, IntPtr appList, uint services, IntPtr serviceList);

    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("rstrtmgr.dll", ExactSpelling = true)]
    private static extern int RmGetList(uint handle, out uint needed, ref uint count,
        [In, Out] Entry[] entries, out uint reasons);

    [DefaultDllImportSearchPaths(DllImportSearchPath.System32)]
    [DllImport("rstrtmgr.dll", ExactSpelling = true)]
    private static extern int RmEndSession(uint handle);

    private readonly uint handle;
    private readonly string marker;
    private bool open, registered;
    private WindowsCacheQuery(uint value, string path) { handle = value; marker = path; open = true; }

    public static WindowsCacheQuery Create(string name)
    {
        if (!Regex.IsMatch(name, @"\AYLTest[0-9a-f]{12}\z") || Marshal.SizeOf(typeof(Entry)) != 668)
            throw new InvalidOperationException();
        string path = @"C:\";
        FileAttributes mask = FileAttributes.Directory | FileAttributes.ReparsePoint;
        foreach (string part in new string[] { "Users", name, "AppData", "Local", "Microsoft", "Windows" })
        {
            path = Path.Combine(path, part);
            if ((File.GetAttributes(path) & mask) != FileAttributes.Directory)
                throw new InvalidOperationException();
        }
        path = Path.Combine(path, "WebCacheLock.dat");
        if ((File.GetAttributes(path) & mask) != 0) throw new InvalidOperationException();

        uint handle;
        if (RmStartSession(out handle, 0, new StringBuilder(33)) != 0)
            throw new InvalidOperationException();
        return new WindowsCacheQuery(handle, path);
    }

    public void Register()
    {
        if (!open || registered ||
            RmRegisterResources(handle, 1, new string[] { marker },
                                0, IntPtr.Zero, 0, IntPtr.Zero) != 0)
            throw new InvalidOperationException();
        registered = true;
    }

    public Holder[] Read()
    {
        Entry[] entries = new Entry[8];
        uint needed, reasons, count = (uint)entries.Length;
        if (!open || !registered || RmGetList(handle, out needed, ref count, entries, out reasons) != 0 ||
            count > entries.Length || reasons != 0)
            throw new InvalidOperationException();
        Holder[] result = new Holder[count];
        for (int i = 0; i < count; i++)
            result[i] = new Holder(entries[i].Id, ((long)entries[i].High << 32) | entries[i].Low);
        return result;
    }

    public void Close()
    {
        if (!open) return;
        open = false;
        if (RmEndSession(handle) != 0) throw new InvalidOperationException();
    }
}
