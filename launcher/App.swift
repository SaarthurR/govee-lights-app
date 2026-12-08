import Cocoa
import WebKit

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var web: WKWebView!
    var loading = false
    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        let item = NSMenuItem()
        menu.addItem(item)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Hide Govee Lights", action: #selector(NSApplication.hide(_:)), keyEquivalent: "h")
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
        let windowItem = NSMenuItem()
        menu.addItem(windowItem)
        let windowMenu = NSMenu(title: "Window")
        windowMenu.addItem(withTitle: "Reload", action: #selector(WKWebView.reload(_:)), keyEquivalent: "r")
        windowMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        windowMenu.addItem(withTitle: "Close", action: #selector(NSWindow.performClose(_:)), keyEquivalent: "w")
        windowItem.submenu = windowMenu
        NSApp.mainMenu = menu
        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "theme")
        web = WKWebView(frame: .zero, configuration: config)
        web.uiDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Govee Lights"
        window.delegate = self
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
    // The page's light/dark toggle can differ from the Mac's; the title bar and window color follow the page.
    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let mode = message.body as? String else { return }
        window.appearance = NSAppearance(named: mode == "dark" ? .darkAqua : .aqua)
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
    // Shown while launch.py starts the server: the same bar as the page's launch bar (index.html #boot), which takes over at 20%.
    static let splash = """
    <!DOCTYPE html><html><head><meta name="color-scheme" content="light dark"><style>
    :root { --bg:#f6f5f2; --ink:#1d1d1f; --mute:#66666b; --track:#e4e2dc; --bad:#c0392b; }
    @media (prefers-color-scheme: dark) { :root { --bg:#1b1a18; --ink:#ecebe7; --mute:#a3a19b; --track:#3b3935; --bad:#e2786c; } }
    html, body { height:100%; margin:0; background:var(--bg); cursor:default; -webkit-user-select:none; }
    body { display:flex; flex-direction:column; align-items:center; justify-content:center; gap:16px; font:16px/1.4 -apple-system, system-ui, sans-serif; }
    .bar { width:180px; height:3px; border-radius:99px; background:var(--track); overflow:hidden; }
    .bar i { display:block; height:100%; background:var(--ink); border-radius:inherit; transform-origin:left; transform:scaleX(0); transition:transform 180ms cubic-bezier(.23,1,.32,1); }
    p { margin:0; min-height:22px; font-size:16px; font-weight:500; color:var(--ink); }
    body.bad p { color:var(--bad); }
    </style></head><body>
    <p id="say">Starting the app</p>
    <div class="bar"><i id="bar"></i></div>
    <script>
    let n = 0;
    requestAnimationFrame(() => { bar.style.transform = 'scaleX(.08)'; n = .08; });
    const creep = setInterval(() => { n += (.2 - n) * .15; bar.style.transform = `scaleX(${n})`; }, 200);
    setTimeout(() => { say.textContent = 'Still starting. This can take a minute.'; }, 10000);
    function failed() { clearInterval(creep); document.body.classList.add('bad'); say.textContent = 'Lights could not start'; }
    </script></body></html>
    """
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil)
        load()
        return true
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }
    // First close or quit only: say the lights keep going (the server is a separate LaunchAgent), like Signal's "still running" note.
    func tellOnce(then done: @escaping () -> Void) -> Bool {
        guard !UserDefaults.standard.bool(forKey: "toldKeepsRunning"), window.isVisible else { return false }
        UserDefaults.standard.set(true, forKey: "toldKeepsRunning")
        let alert = NSAlert()
        alert.messageText = "Your lights keep going"
        alert.informativeText = "Closing this window does not stop your lights or timers."
        alert.addButton(withTitle: "Got it")
        alert.beginSheetModal(for: window) { _ in done() }
        return true
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { !tellOnce { sender.close() } }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        tellOnce { sender.reply(toApplicationShouldTerminate: true) } ? .terminateLater : .terminateNow
    }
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
