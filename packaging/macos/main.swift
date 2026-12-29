// Pantheon.app: a native window around Pantheon's local server.
//
// On launch it starts the bundled Python (Contents/Resources/python) running `python -m pantheon app`, waits until
// http://127.0.0.1:8760 answers, and shows it in a WKWebView. Links to other sites open in the default browser.
// Data and settings live in ~/Library/Application Support/Pantheon, never inside the (read-only, signed) bundle.
// Quitting the app stops the server; closing the window only hides it, so a running job keeps going.

import Cocoa
import WebKit

let port = Int(ProcessInfo.processInfo.environment["PANTHEON_APP_PORT"] ?? "") ?? 8760      // another port: tests only
let appURL = URL(string: "http://127.0.0.1:\(port)/")!

/// The page fills the whole window, title bar included, so WebKit gets every click up there. The page reports a press on
/// its header (see dragScript) and the window is then moved with the real mouse event remembered here.
final class PageView: WKWebView {
    var lastDown: NSEvent?
    override func mouseDown(with event: NSEvent) { lastDown = event; super.mouseDown(with: event) }
}

let dragScript = """
document.documentElement.classList.add('macapp');
document.addEventListener('mousedown', e => {
  if (e.button !== 0 || !(e.target instanceof Element)) return;
  if (e.target.closest('button,a,input,select,textarea,label,summary,video')) return;
  if (!(e.clientY < 28 || e.target.closest('header') || document.body.hasAttribute('data-drag'))) return;
  e.preventDefault();
  window.webkit.messageHandlers.titlebar.postMessage(e.detail >= 2 ? 'zoom' : 'drag');
}, true);
"""

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, NSWindowDelegate, WKScriptMessageHandler {
    var window: NSWindow!
    var web: PageView!
    var server: Process?
    var logHandle: FileHandle?
    var quitting = false

    // MARK: paths
    let res = Bundle.main.resourceURL!
    lazy var support: URL = {
        if let t = ProcessInfo.processInfo.environment["PANTHEON_APP_HOME"] { return URL(fileURLWithPath: t) }    // tests only
        let u = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Pantheon", isDirectory: true)
        try? FileManager.default.createDirectory(at: u.appendingPathComponent("logs"), withIntermediateDirectories: true)
        return u
    }()

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()
        buildWindow()
        showSplash("Starting Pantheon…")
        if serverAnswers() {
            fail("Pantheon is already running",
                 "Another copy of Pantheon (perhaps started from Terminal) is using port \(port). Quit it, then open Pantheon again.")
            return
        }
        startServer()
        waitForServer(deadline: Date().addingTimeInterval(90))
    }

    // MARK: server
    func startServer() {
        let p = Process()
        p.executableURL = res.appendingPathComponent("python/bin/python3.10")
        p.arguments = ["-m", "pantheon", "app", "--no-browser", "--port", "\(port)"]
        p.currentDirectoryURL = support
        var env = ProcessInfo.processInfo.environment
        env["PANTHEON_HOME"] = support.path
        env["PANTHEON_DOCS_DIR"] = res.appendingPathComponent("docs").path
        env["PANTHEON_SCHEDULER_LABEL"] = "app.pantheon.scheduler"
        env["PATH"] = res.appendingPathComponent("bin").path + ":/usr/bin:/bin:/usr/sbin:/sbin"
        env["PYTHONNOUSERSITE"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"                                    // never write into the signed bundle
        env["PYTHONPYCACHEPREFIX"] = support.appendingPathComponent("cache/pycache").path
        env["NUMBA_CACHE_DIR"] = support.appendingPathComponent("cache/numba").path
        env["PYTHONUNBUFFERED"] = "1"
        env.removeValue(forKey: "PYTHONHOME"); env.removeValue(forKey: "PYTHONPATH")
        env.removeValue(forKey: "PANTHEON_DATA_DIR"); env.removeValue(forKey: "GF_DATA_DIR")
        p.environment = env
        let logURL = support.appendingPathComponent("logs/app.log")
        if !FileManager.default.fileExists(atPath: logURL.path) { FileManager.default.createFile(atPath: logURL.path, contents: nil) }
        if let h = try? FileHandle(forWritingTo: logURL) {
            h.seekToEndOfFile()
            h.write("\n--- Pantheon.app started \(Date()) ---\n".data(using: .utf8)!)
            p.standardOutput = h; p.standardError = h; logHandle = h
        }
        p.terminationHandler = { [weak self] proc in
            DispatchQueue.main.async {
                guard let self = self, !self.quitting else { return }
                self.fail("Pantheon stopped unexpectedly",
                          "The engine exited (code \(proc.terminationStatus)). Details are in \(logURL.path). Open Pantheon again to restart it.")
            }
        }
        do { try p.run(); server = p } catch {
            fail("Pantheon couldn't start", "\(error.localizedDescription)")
        }
    }

    func serverAnswers() -> Bool {
        var req = URLRequest(url: appURL.appendingPathComponent("api/home")); req.timeoutInterval = 1
        let sem = DispatchSemaphore(value: 0); var ok = false
        URLSession.shared.dataTask(with: req) { _, resp, _ in
            ok = (resp as? HTTPURLResponse)?.statusCode == 200; sem.signal()
        }.resume()
        _ = sem.wait(timeout: .now() + 2)
        return ok
    }

    func waitForServer(deadline: Date) {
        DispatchQueue.global().async {
            while Date() < deadline {
                if self.server?.isRunning == false { return }
                if self.serverAnswers() {
                    DispatchQueue.main.async { self.web.load(URLRequest(url: appURL)) }
                    return
                }
                Thread.sleep(forTimeInterval: 0.4)
            }
            DispatchQueue.main.async {
                self.fail("Pantheon is taking too long to start", "Check \(self.support.path)/logs/app.log, then open Pantheon again.")
            }
        }
    }

    func stopServer() {
        quitting = true
        guard let p = server, p.isRunning else { return }
        p.terminate()                                           // SIGTERM; jobs that were mid-way resume next time
        let until = Date().addingTimeInterval(4)
        while p.isRunning && Date() < until { Thread.sleep(forTimeInterval: 0.1) }
        if p.isRunning { kill(p.processIdentifier, SIGKILL) }
    }

    func applicationWillTerminate(_ note: Notification) { stopServer() }
    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { false }
    func applicationShouldHandleReopen(_ app: NSApplication, hasVisibleWindows: Bool) -> Bool {
        window.makeKeyAndOrderFront(nil); return true
    }
    func windowShouldClose(_ sender: NSWindow) -> Bool { sender.orderOut(nil); return false }   // hide, keep working

    // MARK: window
    func buildWindow() {
        let cfg = WKWebViewConfiguration()
        cfg.preferences.isElementFullscreenEnabled = true
        cfg.mediaTypesRequiringUserActionForPlayback = []
        cfg.websiteDataStore = .default()
        cfg.userContentController.addUserScript(WKUserScript(source: dragScript, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        cfg.userContentController.add(self, name: "titlebar")
        web = PageView(frame: .zero, configuration: cfg)
        web.navigationDelegate = self
        web.uiDelegate = self
        web.setValue(false, forKey: "drawsBackground")          // no white flash: the page paints its own dark background
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1320, height: 880),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        window.title = "Pantheon"
        window.titlebarAppearsTransparent = true
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(red: 0.047, green: 0.039, blue: 0.114, alpha: 1)
        window.minSize = NSSize(width: 820, height: 600)
        window.contentView = web
        window.delegate = self
        window.setFrameAutosaveName("PantheonMain")
        if !window.setFrameUsingName("PantheonMain") { window.center() }
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    /// Pressing the header moves the window; double-clicking it does what System Settings says (zoom or minimise).
    func userContentController(_ c: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.name == "titlebar", let what = message.body as? String else { return }
        if what == "zoom" {
            switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {
            case "Minimize": window.performMiniaturize(nil)
            case "None": break
            default: window.performZoom(nil)
            }
        } else if let down = web.lastDown, NSEvent.pressedMouseButtons & 1 == 1 {
            window.performDrag(with: down)
        }
    }

    func showSplash(_ text: String, detail: String = "") {
        let logo = (try? Data(contentsOf: res.appendingPathComponent("AppIcon.png")))?.base64EncodedString() ?? ""
        let html = """
        <html><body data-drag style="margin:0;height:100vh;display:grid;place-items:center;background:radial-gradient(900px 500px at 70% -10%,rgba(122,84,255,.2),transparent 60%),#0c0a1d;
        color:#eeebf8;font:15px -apple-system,sans-serif;-webkit-user-select:none"><div style="text-align:center">
        <img src="data:image/png;base64,\(logo)" style="width:120px;height:120px;border-radius:26px;box-shadow:0 20px 60px -10px rgba(242,195,92,.35)">
        <div style="font:600 30px 'Iowan Old Style',Palatino,Georgia,serif;letter-spacing:9px;margin:20px 0 8px;color:#f2c35c">PANTHEON</div>
        <div style="color:#9b95bd">\(text)</div><div style="color:#6f6993;font-size:12.5px;max-width:460px;margin-top:10px">\(detail)</div>
        </div></body></html>
        """
        web.loadHTMLString(html, baseURL: nil)
    }

    func fail(_ title: String, _ detail: String) {
        showSplash(title, detail: detail.replacingOccurrences(of: "<", with: "&lt;"))
    }

    // MARK: links, file pickers, new windows
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { return decisionHandler(.allow) }
        let local = url.host == "127.0.0.1" || url.host == "localhost"
        if url.scheme == "about" || url.scheme == "data" || local { return decisionHandler(.allow) }
        if url.scheme == "http" || url.scheme == "https" || url.scheme == "mailto" {
            NSWorkspace.shared.open(url)                        // developer consoles, guides' links: the real browser
        }
        decisionHandler(.cancel)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url { NSWorkspace.shared.open(url) }   // target=_blank
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = false
        panel.beginSheetModal(for: window) { r in completionHandler(r == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { retryLater() }
    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { retryLater() }
    func retryLater() {
        guard server?.isRunning == true else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { self.web.load(URLRequest(url: appURL)) }
    }

    // MARK: menus (Edit is needed for Cmd+C / Cmd+V in text fields, e.g. pasting a key)
    @objc func reload() { web.reload() }
    @objc func showLogs() { NSWorkspace.shared.open(support.appendingPathComponent("logs")) }
    @objc func showData() { NSWorkspace.shared.open(support) }

    func buildMenu() {
        let main = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) {
            let it = NSMenuItem(); let m = NSMenu(title: title)
            items.forEach { m.addItem($0) }; it.submenu = m; main.addItem(it)
        }
        func item(_ t: String, _ a: Selector?, _ k: String, _ mods: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let i = NSMenuItem(title: t, action: a, keyEquivalent: k); i.keyEquivalentModifierMask = mods; return i
        }
        add("Pantheon", [item("About Pantheon", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""),
                         .separator(),
                         item("Hide Pantheon", #selector(NSApplication.hide(_:)), "h"),
                         item("Hide Others", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
                         .separator(),
                         item("Quit Pantheon", #selector(NSApplication.terminate(_:)), "q")])
        add("Edit", [item("Undo", Selector(("undo:")), "z"), item("Redo", Selector(("redo:")), "z", [.command, .shift]),
                     .separator(),
                     item("Cut", #selector(NSText.cut(_:)), "x"), item("Copy", #selector(NSText.copy(_:)), "c"),
                     item("Paste", #selector(NSText.paste(_:)), "v"), item("Select All", #selector(NSText.selectAll(_:)), "a")])
        let r = item("Reload", #selector(reload), "r"); r.target = self
        add("View", [r, item("Enter Full Screen", #selector(NSWindow.toggleFullScreen(_:)), "f", [.command, .control])])
        add("Window", [item("Minimize", #selector(NSWindow.miniaturize(_:)), "m"),
                       item("Close", #selector(NSWindow.performClose(_:)), "w")])
        let l = item("Show Logs", #selector(showLogs), ""); l.target = self
        let d = item("Show Data Folder", #selector(showData), ""); d.target = self
        add("Help", [l, d])
        NSApp.mainMenu = main
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
