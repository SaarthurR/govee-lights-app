import Cocoa
import WebKit

final class App: NSObject, NSApplicationDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate, WKScriptMessageHandler, NSMenuDelegate {
    var window: NSWindow!
    var web: WKWebView!
    var loading = false
    private var statusItem: NSStatusItem?
    private var serverURL: URL?
    private var wantsPhoneQR = false
    private var menuRead = UUID()

    func applicationDidFinishLaunching(_ notification: Notification) {
        let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        let icon = NSImage(systemSymbolName: "lightbulb", accessibilityDescription: "Govee Lights")
        icon?.isTemplate = true
        statusItem.button?.image = icon
        let statusMenu = NSMenu()
        statusMenu.delegate = self
        statusItem.menu = statusMenu
        self.statusItem = statusItem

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
        web.navigationDelegate = self
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable], backing: .buffered, defer: false)
        window.title = "Govee Lights"
        window.isReleasedWhenClosed = false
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
        openLights()
    }

    private struct LightsState: Decodable {
        struct Light: Decodable {
            let name: String
            let on: Bool
            let error: String?
        }
        let lights: [String: Light]
    }

    private struct Schedule: Decodable {
        struct Next: Decodable {
            let at: String
            let id: String
        }
        struct Timer: Decodable {
            let id: String
            let action: String
        }
        let use: Bool
        let next: Next?
        let timers: [Timer]
    }

    private var apiURL: URL? {
        guard let url = serverURL, let port = url.port else { return nil }
        return URL(string: "http://127.0.0.1:\(port)")
    }

    private final class MenuResponses: @unchecked Sendable {
        let finished = DispatchGroup()
        private let lock = NSLock()
        private var data: [String: Data] = [:]

        func store(_ response: Data, for path: String) { lock.withLock { data[path] = response } }
        func read() -> [String: Data] { lock.withLock { data } }
    }

    private func readMenu(_ done: @escaping ([String: Data]) -> Void) {
        guard let base = apiURL else { done([:]); return }
        let responses = MenuResponses()
        for path in ["/api/state", "/api/schedule"] {
            responses.finished.enter()
            let url = URL(string: path, relativeTo: base)!
            let request = URLRequest(url: url, cachePolicy: .reloadIgnoringLocalCacheData)
            URLSession.shared.dataTask(with: request) { data, response, _ in
                if let data = data, (response as? HTTPURLResponse)?.statusCode == 200 {
                    responses.store(data, for: path)
                }
                responses.finished.leave()
            }.resume()
        }
        responses.finished.notify(queue: .global()) {
            RunLoop.main.perform(inModes: [.default, .eventTracking]) { done(responses.read()) }
        }
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        let read = UUID()
        menuRead = read
        renderMenu(menu, responses: nil)
        readMenu { [weak self, weak menu] responses in
            guard let self = self, let menu = menu, self.menuRead == read else { return }
            self.renderMenu(menu, responses: responses)
        }
    }

    private func renderMenu(_ menu: NSMenu, responses: [String: Data]?) {
        let decoder = JSONDecoder()
        let state = responses?["/api/state"].flatMap { try? decoder.decode(LightsState.self, from: $0) }
        let lights = state?.lights ?? [:]
        let ordered = lights.sorted {
            let names = $0.value.name.localizedStandardCompare($1.value.name)
            return names == .orderedSame ? $0.key < $1.key : names == .orderedAscending
        }
        let on = lights.values.filter { $0.on && ($0.error ?? "").isEmpty }.count
        let header: String
        if responses == nil {
            header = "Loading lights…"
        } else if state == nil {
            header = "Can’t reach your lights"
        } else if lights.isEmpty {
            header = "No lights set up"
        } else {
            header = "\(lights.count) light\(lights.count == 1 ? "" : "s") · \(on) on"
        }
        menu.removeAllItems()
        addMenuItem(menu, header)
        menu.addItem(.separator())
        for (id, light) in ordered {
            if !(light.error ?? "").isEmpty {
                addMenuItem(menu, "\(light.name) · Unavailable", "lightbulb")
                continue
            }
            let row = addMenuItem(menu, light.name, light.on ? "lightbulb.fill" : "lightbulb", #selector(setPower(_:)))
            row.state = light.on ? .on : .off
            row.representedObject = id
        }
        if !lights.isEmpty {
            let anyOn = lights.values.contains { $0.on }
            let all = addMenuItem(menu, anyOn ? "Turn all off" : "Turn all on", "power", #selector(setPower(_:)))
            all.representedObject = "all"
            all.tag = anyOn ? 0 : 1
            if let data = responses?["/api/schedule"], let next = nextTimer(data, lights: ordered) {
                menu.addItem(.separator())
                addMenuItem(menu, next, "clock")
            }
            menu.addItem(.separator())
        }
        addMenuItem(menu, "Open Lights", "macwindow", #selector(openLights))
        addMenuItem(menu, "Open on phone…", "iphone", #selector(openOnPhone))
        menu.addItem(.separator())
        addMenuItem(menu, "Quit Govee Lights", "power", #selector(quit))
    }

    private func nextTimer(_ data: Data, lights: [(key: String, value: LightsState.Light)]) -> String? {
        guard let schedules = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        let decoder = JSONDecoder()
        let candidates = lights.compactMap { id, light -> (name: String, at: String, action: String)? in
            guard let value = schedules[id] as? [String: Any], let raw = try? JSONSerialization.data(withJSONObject: value),
                  let schedule = try? decoder.decode(Schedule.self, from: raw), schedule.use, let next = schedule.next,
                  let timer = schedule.timers.first(where: { $0.id == next.id }) else { return nil }
            return (light.name, next.at, timer.action)
        }
        guard let at = candidates.map({ $0.at }).min() else { return nil }
        let groups = Dictionary(grouping: candidates.filter { $0.at == at }, by: { $0.action })
        let changes = groups.sorted { $0.key < $1.key }.map { action, group in
            let names = group.count == lights.count && lights.count > 1 ? "All" : group.map { $0.name }.joined(separator: ", ")
            return "\(names) \(action)"
        }
        let parser = DateFormatter()
        parser.locale = Locale(identifier: "en_US_POSIX")
        parser.dateFormat = "yyyy-MM-dd'T'HH:mm"
        guard let date = parser.date(from: at) else { return nil }
        let time = DateFormatter()
        if Calendar.current.isDateInToday(date) {
            time.timeStyle = .short
        } else {
            time.setLocalizedDateFormatFromTemplate("EEEjm")
        }
        return "Next: \(changes.joined(separator: " · ")) at \(time.string(from: date))"
    }

    @discardableResult
    private func addMenuItem(_ menu: NSMenu, _ title: String, _ symbol: String? = nil, _ action: Selector? = nil) -> NSMenuItem {
        let row = NSMenuItem(title: title, action: action, keyEquivalent: "")
        row.target = self
        if let symbol = symbol {
            row.image = NSImage(systemSymbolName: symbol, accessibilityDescription: nil)?
                .withSymbolConfiguration(.init(pointSize: 13, weight: .regular))
            #if compiler(>=6.4)
            if #available(macOS 27.0, *) { row.preferredImageVisibility = .visible }
            #endif
        }
        if action == nil {
            let font = NSFont.systemFont(ofSize: NSFont.smallSystemFontSize, weight: symbol == nil ? .semibold : .regular)
            row.attributedTitle = NSAttributedString(string: title, attributes: [.font: font, .foregroundColor: NSColor.secondaryLabelColor])
            row.isEnabled = false
        }
        menu.addItem(row)
        return row
    }

    @objc private func setPower(_ row: NSMenuItem) {
        guard let id = row.representedObject as? String, let base = apiURL else { return }
        let body: [String: Any] = id == "all" ? ["light": id, "settings": ["on": row.tag == 1]] : ["light": id, "toggle": true]
        var request = URLRequest(url: base.appendingPathComponent("api/set"), timeoutInterval: 5)
        request.httpMethod = "POST"
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try? JSONSerialization.data(withJSONObject: body)
        URLSession.shared.dataTask(with: request) { _, response, _ in
            if (response as? HTTPURLResponse)?.statusCode != 200 {
                DispatchQueue.main.async { NSSound.beep() }
            }
        }.resume()
    }

    @objc private func openLights() {
        let wasClosed = !window.isVisible && !window.isMiniaturized
        NSApp.setActivationPolicy(.regular)
        if window.isMiniaturized { window.deminiaturize(nil) }
        window.makeKeyAndOrderFront(nil)
        if #available(macOS 14.0, *) { NSApp.activate() }
        else { NSApp.activate(ignoringOtherApps: true) }
        if wasClosed || serverURL == nil { load() }
    }

    @objc private func openOnPhone() {
        wantsPhoneQR = true
        openLights()
        showPhoneQRIfReady()
    }

    private func showPhoneQRIfReady() {
        guard wantsPhoneQR, !web.isLoading, let serverURL = serverURL, let page = web.url,
              page.host == serverURL.host, page.port == serverURL.port, page.scheme == serverURL.scheme else { return }
        wantsPhoneQR = false
        web.evaluateJavaScript("if (typeof showQR === 'function' && !document.getElementById('qrBox')?.open) showQR()")
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) { showPhoneQRIfReady() }
    @objc private func quit() { NSApp.terminate(nil) }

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
                if let destination = destination, destination.scheme == "http", destination.port != nil,
                   destination.host == "localhost" || destination.host == "127.0.0.1" {
                    if self.serverURL != destination {
                        self.serverURL = destination
                        self.web.load(URLRequest(url: destination))
                    }
                }
                else {
                    self.web.evaluateJavaScript("failed()")
                    guard self.window.isVisible else { return }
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
        openLights()
        return true
    }
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
    func windowWillClose(_ notification: Notification) {
        wantsPhoneQR = false
        NSApp.setActivationPolicy(.accessory)
    }
    // First close or quit only: say the lights keep going (the server is a separate LaunchAgent), like Signal's "still running" note.
    func tellOnce(quitting: Bool = false, then done: @escaping () -> Void) -> Bool {
        guard !UserDefaults.standard.bool(forKey: "toldKeepsRunning"), window.isVisible else { return false }
        UserDefaults.standard.set(true, forKey: "toldKeepsRunning")
        let alert = NSAlert()
        alert.messageText = "Your lights keep going"
        alert.informativeText = quitting
            ? "Your lights and timers keep running after you quit. Reopen Govee Lights to control them."
            : "Closing this window keeps your lights and timers running. Use the menu bar icon to control your lights or reopen the window."
        alert.addButton(withTitle: "Got it")
        alert.beginSheetModal(for: window) { _ in done() }
        return true
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { !tellOnce { sender.close() } }
    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        tellOnce(quitting: true) { sender.reply(toApplicationShouldTerminate: true) } ? .terminateLater : .terminateNow
    }
    // target="_blank" links (Send feedback, Claude Code help) do nothing in WKWebView without this; open them in the browser
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    #if DEBUG
    func inspectDryMenu(toggle: Bool) -> Int32 {
        serverURL = URL(string: "http://127.0.0.1:8782")
        let menu = NSMenu()
        func refresh() {
            menuNeedsUpdate(menu)
            let deadline = Date().addingTimeInterval(5)
            while menu.items.first?.title == "Loading lights…" && Date() < deadline {
                RunLoop.current.run(until: Date().addingTimeInterval(0.01))
            }
        }
        refresh()
        for row in menu.items {
            print(row.isSeparatorItem ? "---" : "\(row.state.rawValue)\t\(row.isEnabled)\t\(row.title)")
        }
        guard toggle else { return 0 }
        guard let row = menu.items.first(where: { $0.representedObject is String && ($0.representedObject as? String) != "all" }),
              let action = row.action, NSApp.sendAction(action, to: row.target, from: row) else { return 1 }
        let original = row.state
        let id = row.representedObject as? String
        let deadline = Date().addingTimeInterval(5)
        repeat {
            refresh()
            if let updated = menu.items.first(where: { ($0.representedObject as? String) == id }), updated.state != original {
                print("Toggled \(row.title): \(original.rawValue) → \(updated.state.rawValue)")
                return 0
            }
            Thread.sleep(forTimeInterval: 0.05)
        } while Date() < deadline
        return 1
    }
    #endif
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
#if DEBUG
if CommandLine.arguments.contains("--inspect-menu") {
    guard ProcessInfo.processInfo.environment["GOVEE_DRY"] == "1" else { exit(2) }
    _ = NSApplication.shared
    exit(delegate.inspectDryMenu(toggle: CommandLine.arguments.contains("--toggle-first-light")))
}
#endif
NSApplication.shared.delegate = delegate
NSApplication.shared.setActivationPolicy(.regular)
NSApplication.shared.run()
