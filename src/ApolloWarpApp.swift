import AppKit

private let stateDirectory = ProcessInfo.processInfo.environment["APOLLO_WARP_STATE_DIR"]
    .map { URL(fileURLWithPath: $0, isDirectory: true) }
    ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".config/apollo-warp")

private func settings(_ file: String) -> [String: Any] {
    guard let data = try? Data(contentsOf: stateDirectory.appendingPathComponent(file)),
          let values = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { return [:] }
    return values
}

private func sharedToken() -> String? {
    let values = [ProcessInfo.processInfo.environment["APOLLO_WARP_TOKEN"],
                  settings("client.json")["token"] as? String,
                  settings("agent.json")["token"] as? String]
    return values.compactMap { $0 }.first(where: { !$0.isEmpty })
}

private final class FrameSessionDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

private func failure(_ message: String) -> NSError {
    NSError(domain: "ApolloWarp", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
}

private final class WarpButton: NSView {
    var clicked: (() -> Void)?
    private var start = NSPoint.zero
    private var origin = NSPoint.zero
    private var dragged = false

    override func draw(_ dirtyRect: NSRect) {
        NSColor(calibratedRed: 0.10, green: 0.26, blue: 0.34, alpha: 0.88).setFill()
        NSBezierPath(roundedRect: bounds, xRadius: 13, yRadius: 13).fill()
        let title = NSAttributedString(string: "W", attributes: [
            .font: NSFont.boldSystemFont(ofSize: 20), .foregroundColor: NSColor.white
        ])
        title.draw(at: NSPoint(x: (bounds.width - title.size().width) / 2,
                               y: (bounds.height - title.size().height) / 2))
    }

    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

    override func mouseDown(with event: NSEvent) {
        start = NSEvent.mouseLocation
        origin = window?.frame.origin ?? .zero
        dragged = false
    }

    override func mouseDragged(with event: NSEvent) {
        let point = NSEvent.mouseLocation
        let dx = point.x - start.x, dy = point.y - start.y
        if abs(dx) + abs(dy) > 4 { dragged = true }
        if dragged { window?.setFrameOrigin(NSPoint(x: origin.x + dx, y: origin.y + dy)) }
    }

    override func mouseUp(with event: NSEvent) {
        if dragged { snap() } else { clicked?() }
    }

    func snap() {
        guard let window = window, let screen = window.screen ?? NSScreen.main else { return }
        let bounds = screen.visibleFrame
        let frame = window.frame
        let x = frame.midX < bounds.midX ? bounds.minX : bounds.maxX - frame.width
        let y = min(max(frame.minY, bounds.minY), bounds.maxY - frame.height)
        window.setFrameOrigin(NSPoint(x: x, y: y))
    }
}

private final class WarpApp: NSObject, NSApplicationDelegate, NSWindowDelegate, NSMenuDelegate {
    private let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let panel = NSPanel(contentRect: NSRect(x: 100, y: 240, width: 42, height: 42),
                                styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    private let button = WarpButton()
    private let menu = NSMenu()
    private let hosts = NSMenu()
    private var target = UserDefaults.standard.string(forKey: "targetName")
    private var busy = false
    private var preview: NSWindow?
    private let image = NSImageView()
    private let previewLabel = NSTextField(labelWithString: "正在查找副屏…")
    private var frameTimer: Timer?
    private var frameTask: URLSessionDataTask?
    private var previewGeneration = 0
    private let cli = Bundle.main.resourceURL.map { $0.appendingPathComponent("bin/apollo-warp") }
        .flatMap { FileManager.default.isExecutableFile(atPath: $0.path) ? $0 : nil }
        ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/apollo-warp")
    private let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 5
        config.timeoutIntervalForResource = 6
        config.connectionProxyDictionary = [:]
        return URLSession(configuration: config, delegate: FrameSessionDelegate(), delegateQueue: nil)
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        menu.autoenablesItems = false
        menu.delegate = self
        let hostMenu = add("目标主机", to: menu)
        hostMenu.submenu = hosts
        add("🔍 自动发现局域网/ZeroTier 主机 (Discover Hosts)", ["discover", "--save"])
        add("连入", ["connect"])
        add("断开", ["disconnect"])
        addGroup("🕶️ 物理屏黑屏防窥", "privacy", [("开启", "on"), ("关闭", "off")])
        let presets = ["retina_auto", "2560x1440@120", "3840x2160@60", "1920x1080@120"]
        addGroup("分辨率与刷新率", "resolution", presets.map { ($0, $0) })
        addGroup("🎨 YUV 4:4:4 锐利文字", "yuv444", [("开启", "on"), ("关闭", "off")])
        addGroup("⌨️ Cmd ⇄ Ctrl 映射", "swap-keys", [("开启", "on"), ("关闭", "off")])
        addGroup("🪟 虚拟副屏", "monitors", [("1 屏", "1"), ("2 屏", "2")])
        add("打开副屏预览", ["preview"])
        addGroup("剪贴板", "clipboard", [("推送到主机", "push"), ("从主机拉取", "pull")])
        add("重启远端串流服务", ["restart"])
        menu.addItem(.separator())
        add("退出 ApolloWarp", ["quit"])
        refreshHosts()
        statusItem.button?.title = "⚡ Warp"
        statusItem.menu = menu

        panel.contentView = button
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.level = .floating
        panel.hidesOnDeactivate = false
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        button.setAccessibilityLabel("ApolloWarp")
        button.setAccessibilityRole(.button)
        button.setAccessibilityElement(true)
        button.clicked = { [weak self] in
            guard let self = self else { return }
            self.menu.popUp(positioning: nil, at: NSPoint(x: 0, y: 0), in: self.button)
        }
        button.snap()
        panel.orderFrontRegardless()
    }

    @discardableResult
    private func add(_ title: String, to parent: NSMenu, action: Selector? = nil) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: action, keyEquivalent: "")
        item.target = self
        parent.addItem(item)
        return item
    }

    private func add(_ title: String, _ args: [String], to parent: NSMenu? = nil) {
        add(title, to: parent ?? menu, action: #selector(runAction(_:))).representedObject = args
    }

    private func addGroup(_ title: String, _ command: String, _ choices: [(String, String)]) {
        let submenu = NSMenu()
        for (label, value) in choices { add(label, [command, value], to: submenu) }
        add(title, to: menu).submenu = submenu
    }

    func menuWillOpen(_ menu: NSMenu) { refreshHosts() }

    private func refreshHosts() {
        let names = settings("hosts.json").keys.sorted()
        let selected = target.flatMap { names.contains($0) ? $0 : nil } ?? names.first
        if selected != target { preview?.close() }
        target = selected
        hosts.removeAllItems()
        for name in names {
            let item = add(name, to: hosts, action: #selector(selectHost(_:)))
            item.state = name == target ? .on : .off
        }
        let label = target ?? "未配置"
        menu.items[0].title = "目标主机 · \(label)"
        button.toolTip = "ApolloWarp · \(label)"
    }

    @objc private func selectHost(_ sender: NSMenuItem) {
        if target != sender.title { preview?.close() }
        target = sender.title
        UserDefaults.standard.set(sender.title, forKey: "targetName")
        refreshHosts()
    }

    @objc private func runAction(_ sender: NSMenuItem) {
        guard let args = sender.representedObject as? [String] else { return }
        if args == ["quit"] { NSApp.terminate(nil); return }
        if args == ["preview"] { showPreview(); return }
        guard !busy else { showError(failure("上一条命令仍在运行")); return }
        let selected = target
        let name = selected ?? "ApolloWarp"
        busy = true
        statusItem.button?.title = "⚡ Warp …"
        DispatchQueue.global(qos: .userInitiated).async {
            let result = Result { try self.runCLI(args, target: selected) }
            DispatchQueue.main.async {
                self.busy = false
                self.statusItem.button?.title = "⚡ Warp"
                switch result {
                case .failure(let error): self.showError(failure("\(name) — \(error.localizedDescription)"))
                case .success:
                    if args.first == "discover" { self.refreshHosts() }
                    if args == ["monitors", "2"], self.target == selected { self.showPreview() }
                    if args == ["monitors", "1"], self.target == selected { self.preview?.close() }
                }
            }
        }
    }

    private func runCLI(_ args: [String], target selected: String?) throws -> Data {
        let process = Process()
        let output = Pipe()
        process.executableURL = cli
        process.arguments = (selected.map { ["--target=\($0)"] } ?? []) + args
        var env = ProcessInfo.processInfo.environment
        env["PATH"] = "\(cli.deletingLastPathComponent().path):/opt/homebrew/bin:/usr/local/bin:" +
            (env["PATH"] ?? "/usr/bin:/bin")
        process.environment = env
        process.standardInput = FileHandle.nullDevice
        process.standardOutput = output
        process.standardError = output
        try process.run()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else {
            let detail = String(decoding: data.prefix(1600), as: UTF8.self)
            throw failure(detail.isEmpty ? "命令退出码 \(process.terminationStatus)" : detail)
        }
        return data
    }

    private func showError(_ error: Error) {
        let alert = NSAlert(error: error)
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    private func showPreview() {
        if let preview = preview {
            preview.makeKeyAndOrderFront(nil)
            return
        }
        guard let selected = target else { showError(failure("请先配网并发现主机")); return }
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 760, height: 450),
                              styleMask: [.titled, .resizable, .closable, .miniaturizable],
                              backing: .buffered, defer: false)
        window.title = "\(selected) · 副屏预览"
        window.isReleasedWhenClosed = false
        window.delegate = self
        let content = NSView()
        window.contentView = content
        image.imageScaling = .scaleProportionallyUpOrDown
        image.image = nil
        previewLabel.stringValue = "正在查找副屏…"
        previewLabel.lineBreakMode = .byTruncatingTail
        for view in [image as NSView, previewLabel as NSView] {
            view.translatesAutoresizingMaskIntoConstraints = false
            content.addSubview(view)
        }
        NSLayoutConstraint.activate([
            image.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            image.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            image.topAnchor.constraint(equalTo: content.topAnchor),
            image.bottomAnchor.constraint(equalTo: previewLabel.topAnchor, constant: -4),
            previewLabel.leadingAnchor.constraint(equalTo: content.leadingAnchor, constant: 8),
            previewLabel.trailingAnchor.constraint(equalTo: content.trailingAnchor, constant: -8),
            previewLabel.bottomAnchor.constraint(equalTo: content.bottomAnchor, constant: -6)
        ])
        preview = window
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        let generation = previewGeneration
        DispatchQueue.global(qos: .userInitiated).async {
            let endpoint = Result { () -> URL in
                let data = try self.runCLI(["status"], target: selected)
                let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
                guard let host = json?["host"] as? String,
                      let port = json?["port"] as? Int,
                      let url = URL(string: "http://\(host):\(port)/api/display/secondary-frame") else {
                    throw failure("代理状态没有返回有效的主机地址")
                }
                return url
            }
            DispatchQueue.main.async {
                guard generation == self.previewGeneration else { return }
                switch endpoint {
                case .failure(let error): self.previewLabel.stringValue = error.localizedDescription
                case .success(let url):
                    self.fetchFrame(url, generation)
                    self.frameTimer = Timer.scheduledTimer(withTimeInterval: 1, repeats: true) { [weak self] _ in
                        self?.fetchFrame(url, generation)
                    }
                }
            }
        }
    }

    private func fetchFrame(_ url: URL, _ generation: Int) {
        guard frameTask == nil else { return }
        var request = URLRequest(url: url)
        request.setValue(sharedToken(), forHTTPHeaderField: "X-Warp-Token")
        frameTask = session.dataTask(with: request) { [weak self] data, response, error in
            DispatchQueue.main.async {
                guard let self = self, generation == self.previewGeneration else { return }
                self.frameTask = nil
                if let data = data, (response as? HTTPURLResponse)?.statusCode == 200,
                   let frame = NSImage(data: data) {
                    self.image.image = frame
                    self.previewLabel.stringValue = "副屏 2 · 预览"
                } else {
                    let json = data.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any]
                    self.image.image = nil
                    self.previewLabel.stringValue = json?["error"] as? String ??
                        error?.localizedDescription ?? "无法读取副屏画面"
                }
            }
        }
        frameTask?.resume()
    }

    func windowWillClose(_ notification: Notification) {
        previewGeneration += 1
        frameTimer?.invalidate()
        frameTimer = nil
        frameTask?.cancel()
        frameTask = nil
        preview = nil
        image.image = nil
    }
}

private let app = NSApplication.shared
private let delegate = WarpApp()
app.setActivationPolicy(.accessory)
app.delegate = delegate
app.run()
