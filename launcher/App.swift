import Cocoa
import WebKit

final class App: NSObject, NSApplicationDelegate, WKUIDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var loading = false
    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        let item = NSMenuItem()
        menu.addItem(item)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit Govee Lights", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        item.submenu = appMenu
        let editItem = NSMenuItem()
        menu.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(NSMenuItem.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        NSApp.mainMenu = menu
        web = WKWebView()
        web.uiDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Govee Lights"
        window.collectionBehavior = .fullScreenPrimary
        window.contentView = web
        // Page colors (--bg) behind the web view, so launch never flashes black or white.
        window.backgroundColor = NSColor(name: nil) { $0.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
            ? NSColor(srgbRed: 0x1b / 255.0, green: 0x1a / 255.0, blue: 0x18 / 255.0, alpha: 1)
            : NSColor(srgbRed: 0xf6 / 255.0, green: 0xf5 / 255.0, blue: 0xf2 / 255.0, alpha: 1) }
        web.setValue(false, forKey: "drawsBackground")
        web.loadHTMLString(App.splash, baseURL: nil)
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        load()
    }
    func load() {
        guard !loading else { return }
        loading = true
        DispatchQueue.global().async {
            let task = Process()
            let output = Pipe()
            task.executableURL = URL(fileURLWithPath: Bundle.main.object(forInfoDictionaryKey: "LightsPython") as! String)
            task.arguments = [Bundle.main.object(forInfoDictionaryKey: "LightsLauncher") as! String, "--url"]
            task.standardOutput = output
            task.standardError = Pipe()
            var url: URL?
            do {
                try task.run()
                let data = output.fileHandleForReading.readDataToEndOfFile()
                task.waitUntilExit()
                if task.terminationStatus == 0 {
                    url = URL(string: String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines))
                }
            } catch {}
            let destination = url
            DispatchQueue.main.async {
                self.loading = false
                if let destination = destination {
                    self.web.load(URLRequest(url: destination))
                    self.window.makeKeyAndOrderFront(nil)
                    NSApp.activate(ignoringOtherApps: true)
                }
                else {
                    self.web.evaluateJavaScript("failed()")
                    let alert = NSAlert()
                    alert.messageText = "Lights could not start"
                    alert.informativeText = "Open lights.log in your govee-lights folder for details, or run the installer again."
                    alert.runModal()
                }
            }
        }
    }
    // Shown while launch.py starts the server: five bulbs warm up in turn. Waits 300 ms so a fast start never flashes it.
    static let splash = """
    <!DOCTYPE html><html><head><meta name="color-scheme" content="light dark"><style>
    :root { --bg:#f6f5f2; --ink:#1d1d1f; --mute:#66666b; --off:#e3e1dc; --bad:#c0392b; }
    @media (prefers-color-scheme: dark) { :root { --bg:#1b1a18; --ink:#ecebe7; --mute:#a3a19b; --off:#35332f; --bad:#e2786c; } }
    html, body { height:100%; margin:0; background:var(--bg); cursor:default; -webkit-user-select:none; }
    body { display:flex; flex-direction:column; align-items:center; justify-content:center; gap:20px;
           font:15px/1.4 -apple-system, system-ui, sans-serif; color:var(--ink); opacity:0; animation:in 600ms cubic-bezier(.23,1,.32,1) 300ms forwards; }
    .bulbs { display:flex; gap:12px; }
    .bulbs i { width:10px; height:10px; border-radius:50%; background:var(--off); animation:glow 1.6s ease-in-out infinite; }
    .bulbs i:nth-child(2) { animation-delay:.16s } .bulbs i:nth-child(3) { animation-delay:.32s }
    .bulbs i:nth-child(4) { animation-delay:.48s } .bulbs i:nth-child(5) { animation-delay:.64s }
    p { margin:0; color:var(--mute); font-size:13px; letter-spacing:.01em; transition:color 200ms; }
    body.bad .bulbs i { animation:none; } body.bad p { color:var(--bad); }
    @keyframes glow { 0%, 60%, 100% { background:var(--off); box-shadow:none; } 25% { background:#ffb36b; box-shadow:0 0 14px 2px rgba(255,170,90,.45); } }
    @keyframes in { from { opacity:0; transform:translateY(4px); } to { opacity:1; transform:none; } }
    @media (prefers-reduced-motion: reduce) { .bulbs i { animation:none; } body { animation-duration:1ms; } }
    </style></head><body>
    <div class="bulbs"><i></i><i></i><i></i><i></i><i></i></div>
    <p id="say">Starting your lights</p>
    <script>
    setTimeout(() => { say.textContent = 'Still starting. This can take a minute.'; }, 10000);
    function failed() { document.body.classList.add('bad'); say.textContent = 'Lights could not start'; }
    </script></body></html>
    """
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        load()
        return true
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    // target="_blank" links (Send feedback, Claude Code help) do nothing in WKWebView without this; open them in the browser
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }
}
// The LaunchAgent runs this mode so macOS grants Local Network access to Govee Lights; a bare python agent is silently denied.
let server = Process()
if CommandLine.arguments.contains("--server") {
    server.executableURL = URL(fileURLWithPath: Bundle.main.object(forInfoDictionaryKey: "LightsPython") as! String)
    server.arguments = ["-u", Bundle.main.object(forInfoDictionaryKey: "LightsLauncher") as! String, "--server"]
    signal(SIGTERM) { _ in kill(server.processIdentifier, SIGTERM) }
    try server.run()
    server.waitUntilExit()
    exit(server.terminationStatus)
}
let delegate = App()
NSApplication.shared.delegate = delegate
NSApplication.shared.setActivationPolicy(.regular)
NSApplication.shared.run()
