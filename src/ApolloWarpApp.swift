import AppKit
import CoreImage.CIFilterBuiltins
import Darwin
import SwiftUI

private let environment = ProcessInfo.processInfo.environment
private let home = FileManager.default.homeDirectoryForCurrentUser
private let stateDirectory = environment["APOLLO_WARP_STATE_DIR"]
    .map { URL(fileURLWithPath: $0, isDirectory: true) }
    ?? home.appendingPathComponent(".config/apollo-warp", isDirectory: true)

private func failure(_ message: String) -> NSError {
    NSError(domain: "ApolloWarp", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
}

private func decode<T: Decodable>(_ type: T.Type, _ data: Data) throws -> T {
    try JSONDecoder().decode(type, from: data)
}

private struct Host: Decodable, Equatable {
    let os: String?
    let gpu: String?
    let lan: String?
    let zerotier: String?

    var platform: (label: String, icon: String) {
        switch os?.lowercased() {
        case "windows": return ("Windows", "desktopcomputer")
        case "macos", "darwin": return ("macOS", "laptopcomputer")
        case "linux": return ("Linux", "server.rack")
        default: return (os ?? "Unknown OS", "desktopcomputer")
        }
    }
}

private enum DisplayMode: String {
    case virtual = "Warp Desktop"
    case mirror = "Physical Mirror"

    var title: String { self == .virtual ? "Warp Virtual Display" : rawValue }
}

private enum Preset: String, CaseIterable, Identifiable, Decodable {
    case retina = "retina_auto"
    case qhd = "2560x1440@120"
    case uhd = "3840x2160@60"
    case hd = "1920x1080@120"

    var id: String { rawValue }
    var title: String { self == .retina ? "Retina Auto" : rawValue.replacingOccurrences(of: "x", with: "×") }
    var shortTitle: String {
        switch self {
        case .retina: return "Retina"
        case .qhd: return "2K 120"
        case .uhd: return "4K 60"
        case .hd: return "1080p"
        }
    }
}

private struct DisplayStatus: Decodable {
    let privacy_mode: String
    let resolution: Preset
    let virtual_monitors: Int
    let streaming: Bool
    let app: String?

    var privateDisplay: Bool { privacy_mode == "on" }
}

private struct HostStatus: Decodable {
    let display: DisplayStatus
    let route: String
    let host: String
    let port: Int

    private enum Keys: String, CodingKey { case route, host, port }

    init(display: DisplayStatus, route: String, host: String, port: Int) {
        self.display = display
        self.route = route
        self.host = host
        self.port = port
    }

    init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: Keys.self)
        display = try DisplayStatus(from: decoder)
        route = try values.decode(String.self, forKey: .route)
        host = try values.decode(String.self, forKey: .host)
        port = try values.decode(Int.self, forKey: .port)
    }
}

private struct ClientSettings: Decodable, Equatable {
    var yuv444: Bool? = nil
    var swap_keys: Bool? = nil
    var default_preset: Preset? = nil
    var show_floating_pill: Bool? = nil

    var crispText: Bool { yuv444 ?? true }
    var swapKeys: Bool { swap_keys ?? true }
    var preset: Preset { default_preset ?? .retina }
    var floatingPill: Bool { show_floating_pill ?? true }
}

private struct AgentSettings: Decodable {
    let token: String?
    let apollo_port: Int?
}

private enum Backend {
    static let cli = (Bundle.main.resourceURL?.appendingPathComponent("bin/apollo-warp"))
        .flatMap { FileManager.default.isExecutableFile(atPath: $0.path) ? $0 : nil }
        ?? home.appendingPathComponent(".local/bin/apollo-warp")

    static func read<T: Decodable>(_ type: T.Type, _ filename: String) throws -> T? {
        let path = stateDirectory.appendingPathComponent(filename)
        do {
            return try decode(type, Data(contentsOf: path))
        } catch CocoaError.fileReadNoSuchFile {
            return nil
        }
    }

    static func run(_ arguments: [String], target: String? = nil, local: Bool = false,
                    input: Data? = nil) async throws -> Data {
        let prefix = target.map { ["--target=\($0)"] } ?? (local ? ["--lan=localhost"] : [])
        return try await process(cli, ["--state-dir", stateDirectory.path] + prefix + arguments,
                                 local: local, input: input)
    }

    // Use the same lock and atomic JSON writer as the packaged CLI.
    static func savePreference(_ key: String, _ jsonValue: String) async throws {
        let script = """
        import json
        import sys
        from pathlib import Path
        from apollo_warp.config import read_json, write_json
        from apollo_warp.host_agent import single_instance
        directory = Path(sys.argv[1])
        with single_instance(directory / "client.lock"):
            path = directory / "client.json"
            values = read_json(path, {})
            values[sys.argv[2]] = json.loads(sys.argv[3])
            write_json(path, values)
        """
        _ = try await process(URL(fileURLWithPath: "/usr/bin/env"),
                              ["python3", "-c", script, stateDirectory.path, key, jsonValue])
    }

    static func enroll(_ code: String) async throws {
        let script = """
        import sys
        from apollo_warp.cli import main
        raise SystemExit(main(["--state-dir", sys.argv[1], "enroll", sys.stdin.read()]))
        """
        _ = try await process(URL(fileURLWithPath: "/usr/bin/env"),
                              ["python3", "-c", script, stateDirectory.path], input: Data(code.utf8))
    }

    static func localEngineAvailable() async -> Bool {
        let script = """
        import socket
        import sys
        with socket.create_connection(("localhost", int(sys.argv[1])), timeout=0.8):
            pass
        """
        let agent = try? read(AgentSettings.self, "agent.json")
        return (try? await process(URL(fileURLWithPath: "/usr/bin/env"),
                                  ["python3", "-c", script, String(agent?.apollo_port ?? 47990)])) != nil
    }

    private static func process(_ executable: URL, _ arguments: [String],
                                local: Bool = false, input: Data? = nil) async throws -> Data {
        try await withCheckedThrowingContinuation { continuation in
            DispatchQueue.global(qos: .userInitiated).async {
                continuation.resume(with: Result {
                    let process = Process()
                    let output = Pipe()
                    let errors = Pipe()
                    let stdin = input.map { _ in Pipe() }
                    let resources = cli.resolvingSymlinksInPath().deletingLastPathComponent().deletingLastPathComponent()
                    var env = environment
                    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + (env["PATH"] ?? "/usr/bin:/bin")
                    env["PYTHONPATH"] = resources.path
                    env["PYTHONDONTWRITEBYTECODE"] = "1"
                    if local, let token = (try? read(AgentSettings.self, "agent.json"))?.token, !token.isEmpty {
                        env["APOLLO_WARP_TOKEN"] = token
                    }
                    process.executableURL = executable
                    process.arguments = arguments
                    process.environment = env
                    process.standardInput = stdin.map { $0 as Any } ?? FileHandle.nullDevice
                    process.standardOutput = output
                    process.standardError = errors
                    try process.run()
                    return try collect(process, output: output, errors: errors, stdin: stdin, input: input)
                })
            }
        }
    }

    private static func collect(_ process: Process, output: Pipe, errors: Pipe,
                                stdin: Pipe?, input: Data?) throws -> Data {
        // Read stderr with a concurrent drain and synchronize through a group before reading its result.
        let diagnostic = Diagnostic()
        let group = DispatchGroup()
        DispatchQueue.global(qos: .userInitiated).async(group: group) {
            let reader = errors.fileHandleForReading
            while let chunk = try? reader.read(upToCount: 4096), !chunk.isEmpty {
                if diagnostic.data.count < 1600 {
                    diagnostic.data.append(chunk.prefix(1600 - diagnostic.data.count))
                }
            }
        }
        if let stdin, let input {
            DispatchQueue.global(qos: .userInitiated).async(group: group) {
                _ = fcntl(stdin.fileHandleForWriting.fileDescriptor, F_SETNOSIGPIPE, 1)
                _ = try? stdin.fileHandleForWriting.write(contentsOf: input)
                try? stdin.fileHandleForWriting.close()
            }
        }
        let data = output.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        group.wait()
        guard process.terminationStatus == 0 else {
            let detail = String(decoding: diagnostic.data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            throw failure(detail.isEmpty ? "Command exited with code \(process.terminationStatus)." : detail)
        }
        return data
    }

    private final class Diagnostic: @unchecked Sendable {
        var data = Data()
    }
}

private final class FrameSessionDelegate: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask,
                    willPerformHTTPRedirection response: HTTPURLResponse, newRequest request: URLRequest,
                    completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

private enum Frames {
    static let session: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 3
        config.timeoutIntervalForResource = 4
        config.connectionProxyDictionary = [:]
        config.urlCache = nil
        return URLSession(configuration: config, delegate: FrameSessionDelegate(), delegateQueue: nil)
    }()

    static func load(_ endpoint: FrameEndpoint) async throws -> Data {
        var request = URLRequest(url: endpoint.url)
        request.setValue(endpoint.token, forHTTPHeaderField: "X-Warp-Token")
        let (data, response) = try await session.data(for: request)
        guard (response as? HTTPURLResponse)?.statusCode == 200 else {
            struct ErrorResponse: Decodable { let error: String }
            throw failure((try? decode(ErrorResponse.self, data).error) ?? "The host could not provide a frame.")
        }
        return data
    }
}

private struct FrameEndpoint: Equatable {
    let url: URL
    let token: String?
}

private struct Notice: Equatable {
    let text: String
    var tone: Tone = .info

    enum Tone { case info, success, error }

    var icon: String {
        switch tone {
        case .info: return "info.circle"
        case .success: return "checkmark.circle.fill"
        case .error: return "exclamationmark.circle.fill"
        }
    }

    var color: Color {
        switch tone {
        case .info: return Palette.muted
        case .success: return Palette.teal
        case .error: return Palette.coral
        }
    }
}

@MainActor
private final class WarpModel: ObservableObject {
    @Published private(set) var hosts: [String: Host] = [:]
    @Published private(set) var statuses: [String: HostStatus] = [:]
    @Published private(set) var checkedHosts = Set<String>()
    @Published private(set) var selected = UserDefaults.standard.string(forKey: "targetName") ?? ""
    @Published private(set) var settings = ClientSettings()
    @Published private(set) var busy = false
    @Published private(set) var notice: Notice?
    @Published private(set) var enrollmentCode = ""
    @Published private(set) var codeQR: NSImage?
    @Published private(set) var localAgentOnline: Bool?
    @Published private(set) var localEngineOnline: Bool?
    @Published private(set) var clipboardHistory: [String: ClipboardSync] = [:]
    @Published private var modeChoices = UserDefaults.standard.dictionary(forKey: "displayModes") as? [String: String] ?? [:]
    @Published private var pendingStreams: [String: Date] = [:]
    @Published private var credential: String?
    private var pollTask: Task<Void, Never>?
    private var revision = 0
    private var stateError: String?

    struct ClipboardSync {
        let verb: String
        let time: Date
        let count: Int
    }

    var names: [String] { hosts.keys.sorted { $0.localizedStandardCompare($1) == .orderedAscending } }
    var onlineCount: Int { statuses.count }
    var selectedHost: String? { hosts[selected] == nil ? nil : selected }

    func start() {
        refreshDisk()
        pollTask = Task { [weak self] in
            while !Task.isCancelled {
                let start = ContinuousClock.now
                await self?.poll()
                try? await ContinuousClock().sleep(until: start.advanced(by: .seconds(5)))
            }
        }
    }

    func stop() { pollTask?.cancel() }

    func select(_ name: String) {
        guard hosts[name] != nil, name != selected else { return }
        selected = name
        UserDefaults.standard.set(name, forKey: "targetName")
    }

    func stepHost(_ offset: Int) {
        let choices = names
        guard let index = choices.firstIndex(of: selected), choices.count > 1 else { return }
        select(choices[(index + offset + choices.count) % choices.count])
    }

    private func refreshDisk() {
        do {
            let saved = try Backend.read(ClientSettings.self, "client.json") ?? ClientSettings()
            if saved != settings { settings = saved }
            struct Credential: Decodable { let token: String? }
            let client = try Backend.read(Credential.self, "client.json")
            let agent = try Backend.read(Credential.self, "agent.json")
            let token = [environment["APOLLO_WARP_TOKEN"], client?.token, agent?.token]
                .compactMap { $0 }.first { !$0.isEmpty }
            if token != credential {
                credential = token
                enrollmentCode = ""
                codeQR = nil
                statuses = [:]
                checkedHosts = []
            }

            let updated = try Backend.read([String: Host].self, "hosts.json") ?? [:]
            if hosts != updated {
                statuses = statuses.filter { hosts[$0.key] == updated[$0.key] }
                checkedHosts = checkedHosts.filter { hosts[$0] == updated[$0] }
                pendingStreams = pendingStreams.filter { updated[$0.key] != nil }
                hosts = updated
            }
            if hosts[selected] == nil, let first = names.first { select(first) }
            if let error = stateError, notice?.text == error { notice = nil }
            stateError = nil
        } catch {
            let message = "Could not read Apollo Warp configuration. \(error.localizedDescription)"
            if stateError != message {
                stateError = message
                notify(message, .error)
            }
        }
    }

    private func poll() async {
        guard !busy else { return }
        refreshDisk()
        let version = revision
        async let localAgent = Self.status(local: true)
        async let engine = Backend.localEngineAvailable()
        let targets = names
        // Limit simultaneous CLI subprocesses even when a large host list was enrolled.
        for start in stride(from: 0, to: targets.count, by: 8) {
            let batch = targets[start..<min(start + 8, targets.count)]
            await withTaskGroup(of: (String, HostStatus?).self) { group in
                for name in batch {
                    group.addTask { (name, await Self.status(target: name)) }
                }
                for await (name, result) in group {
                    guard !Task.isCancelled, revision == version, !busy else { group.cancelAll(); continue }
                    if let result { statuses[name] = result } else { statuses.removeValue(forKey: name) }
                    checkedHosts.insert(name)
                    if result?.display.streaming == true || pendingStreams[name].map({ $0 <= Date() }) == true {
                        pendingStreams.removeValue(forKey: name)
                    }
                }
            }
            if Task.isCancelled || revision != version || busy { break }
        }
        let (local, engineUp) = await (localAgent, engine)
        guard !Task.isCancelled, revision == version, !busy else { return }
        localAgentOnline = local != nil
        localEngineOnline = engineUp
    }

    nonisolated private static func status(target: String? = nil, local: Bool = false) async -> HostStatus? {
        guard let data = try? await Backend.run(["status"], target: target, local: local) else { return nil }
        return try? decode(HostStatus.self, data)
    }

    func displayMode(_ name: String) -> DisplayMode {
        let value = statuses[name]?.display.app ?? modeChoices[name]
        return value.flatMap(DisplayMode.init(rawValue:)) ?? .virtual
    }

    func changeMode(_ name: String) {
        let next: DisplayMode = displayMode(name) == .virtual ? .mirror : .virtual
        modeChoices[name] = next.rawValue
        UserDefaults.standard.set(modeChoices, forKey: "displayModes")
        notify("\(name) will use \(next.title) on its next connection.", .success)
    }

    func preset(_ name: String) -> Preset {
        guard let remote = statuses[name]?.display else { return settings.preset }
        if remote.streaming || remote.resolution != .retina { return remote.resolution }
        let dict = UserDefaults.standard.dictionary(forKey: "explicitPresets") as? [String: String]
        return Preset(rawValue: dict?[name] ?? "")
            .map { _ in remote.resolution } ?? settings.preset
    }

    func connecting(_ name: String) -> Bool { pendingStreams[name] != nil }
    func canConnect(_ name: String) -> Bool {
        !busy && !connecting(name) && statuses[name]?.display.streaming != true && hosts[name] != nil
    }
    func canDisconnect(_ name: String) -> Bool {
        !busy && (connecting(name) || statuses[name]?.display.streaming == true)
    }

    func connect(_ name: String) {
        guard canConnect(name) else { return }
        select(name)
        let mode = displayMode(name)
        let preset = preset(name)
        perform("Connecting to \(name)…") {
            if self.statuses[name]?.display.resolution != preset {
                _ = try await Backend.run(["resolution", preset.rawValue], target: name)
            }
            _ = try await Backend.run(["connect", "--app", mode.rawValue, "--preset", preset.rawValue], target: name)
            self.pendingStreams[name] = Date().addingTimeInterval(20)
            return "Moonlight launched for \(name)."
        }
    }

    func disconnect(_ name: String) {
        perform("Disconnecting \(name)…") {
            _ = try await Backend.run(["disconnect"], target: name)
            self.pendingStreams.removeValue(forKey: name)
            await self.refreshStatus(name)
            return "Disconnected from \(name)."
        }
    }

    func scan() {
        perform("Scanning LAN and ZeroTier…") {
            let data = try await Backend.run(["discover", "--save"])
            let result = try decode([String: Host].self, data)
            self.refreshDisk()
            let count = result.count
            return count == 1 ? "Found 1 host." : "Found \(count) hosts."
        }
    }

    func enroll(_ code: String, onSuccess: @escaping () -> Void) {
        let value = code.trimmingCharacters(in: .whitespacesAndNewlines)
        guard value.hasPrefix("warp://"), value.count > 7 else {
            notify("Enter a valid warp:// enrollment code.", .error)
            return
        }
        perform("Importing enrollment code…") {
            // Keep the forwarded enrollment credential out of the process argument list.
            try await Backend.enroll(value)
            self.refreshDisk()
            onSuccess()
            return "Enrollment imported."
        }
    }

    func exportCode(copy: Bool, local: Bool = false) {
        perform("Generating enrollment code…") {
            let data = try await Backend.run(["export-enroll"], local: local)
            let code = String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
            guard code.hasPrefix("warp://") else { throw failure("The CLI did not return an enrollment code.") }
            if copy {
                try self.writeClipboard(code)
                return "Enrollment code copied."
            }
            self.enrollmentCode = code
            let filter = CIFilter.qrCodeGenerator()
            filter.message = Data(code.utf8)
            if let output = filter.outputImage?.transformed(by: CGAffineTransform(scaleX: 4, y: 4)),
               let image = CIContext().createCGImage(output, from: output.extent) {
                self.codeQR = NSImage(cgImage: image, size: NSSize(width: CGFloat(image.width), height: CGFloat(image.height)))
            } else {
                self.codeQR = nil
            }
            return "Enrollment code ready."
        }
    }

    func hideCode() {
        enrollmentCode = ""
        codeQR = nil
    }

    func togglePrivacy(_ name: String) {
        guard let state = statuses[name]?.display else { return }
        let value = state.privateDisplay ? "off" : "on"
        updateHost(name, ["privacy", value], "Privacy \(value) on \(name).")
    }

    func setMonitors(_ name: String, _ count: Int) {
        guard let state = statuses[name]?.display, count != state.virtual_monitors else { return }
        updateHost(name, ["monitors", String(count)], "\(name) now has \(count) virtual \(count == 1 ? "screen" : "screens").")
    }

    func cycleMonitors(_ name: String) {
        guard let count = statuses[name]?.display.virtual_monitors else { return }
        setMonitors(name, (count % 3) + 1)
    }

    func setPreset(_ name: String, _ preset: Preset) {
        updateHost(name, ["resolution", preset.rawValue], "\(name) resolution set to \(preset.title).") {
            var saved = (UserDefaults.standard.dictionary(forKey: "explicitPresets") as? [String: String]) ?? [:]
            saved[name] = preset.rawValue
            UserDefaults.standard.set(saved, forKey: "explicitPresets")
        }
    }

    private func updateHost(_ name: String, _ args: [String], _ message: String,
                            onSuccess: @escaping () -> Void = {}) {
        perform("Updating \(name)…") {
            let data = try await Backend.run(args, target: name)
            let display = try decode(DisplayStatus.self, data)
            if let previous = self.statuses[name] {
                self.statuses[name] = HostStatus(display: display, route: previous.route, host: previous.host, port: previous.port)
            }
            onSuccess()
            return message
        }
    }

    private func refreshStatus(_ name: String) async {
        let latest = await Self.status(target: name)
        statuses[name] = latest
        checkedHosts.insert(name)
    }

    func setToggle(_ command: String, _ enabled: Bool) {
        let feature = command == "yuv444" ? "YUV 4:4:4" : "Cmd ⇄ Ctrl mapping"
        perform("Saving \(feature)…") {
            _ = try await Backend.run([command, enabled ? "on" : "off"])
            self.refreshDisk()
            return "\(feature) \(enabled ? "enabled" : "disabled") for the next connection."
        }
    }

    func setDefaultPreset(_ preset: Preset) {
        perform("Saving default resolution…") {
            _ = try await Backend.run(["configure-client", "--preset", preset.rawValue])
            try await Backend.savePreference("default_preset", "\"\(preset.rawValue)\"")
            self.refreshDisk()
            return "Default resolution set to \(preset.title)."
        }
    }

    func setFloatingPill(_ visible: Bool) {
        perform("Saving floating control preference…") {
            try await Backend.savePreference("show_floating_pill", visible ? "true" : "false")
            self.refreshDisk()
            return visible ? "Floating control shown." : "Floating control hidden."
        }
    }

    func clipboard(_ name: String, push: Bool) {
        let action = push ? "Pushing clipboard to" : "Pulling clipboard from"
        perform("\(action) \(name)…") {
            let pasteboard = NSPasteboard.general
            let text: String
            if push {
                guard let local = pasteboard.string(forType: .string) else {
                    throw failure("The Mac clipboard has no plain text.")
                }
                let data = Data(local.utf8)
                guard data.count <= 256 * 1024, !local.contains("\0") else {
                    throw failure("Clipboard text must be under 256 KiB and contain no null characters.")
                }
                _ = try await Backend.run(["clipboard", "push", "--stdio"], target: name, input: data)
                text = local
            } else {
                let data = try await Backend.run(["clipboard", "pull", "--stdio"], target: name)
                text = String(decoding: data, as: UTF8.self)
                try self.writeClipboard(text)
            }
            let verb = push ? "Pushed" : "Pulled"
            self.clipboardHistory[name] = ClipboardSync(verb: verb, time: Date(), count: text.count)
            return "\(verb) \(text.count) characters."
        }
    }

    private func writeClipboard(_ text: String) throws {
        let pasteboard = NSPasteboard.general
        pasteboard.clearContents()
        guard pasteboard.setString(text, forType: .string) else { throw failure("Could not write the Mac clipboard.") }
    }

    func restart(_ name: String? = nil) {
        let destination = name ?? "this Mac"
        perform("Restarting the streaming engine on \(destination)…") {
            _ = try await Backend.run(["restart"], target: name, local: name == nil)
            return "Restart requested on \(destination)."
        }
    }

    func frameEndpoint(_ name: String) -> FrameEndpoint? {
        guard let status = statuses[name], status.display.virtual_monitors >= 2,
              status.display.streaming, status.display.app == DisplayMode.virtual.rawValue,
              (1...65535).contains(status.port) else { return nil }
        var components = URLComponents()
        components.scheme = "http"
        components.host = status.host.contains(":") && !status.host.hasPrefix("[")
            ? "[\(status.host)]" : status.host
        components.port = status.port
        components.path = "/api/display/secondary-frame"
        return components.url.map { FrameEndpoint(url: $0, token: credential) }
    }

    func notify(_ message: String, _ tone: Notice.Tone = .info) {
        notice = Notice(text: message, tone: tone)
    }

    private func perform(_ progress: String, operation: @escaping @MainActor () async throws -> String) {
        guard !busy else { return }
        revision += 1
        busy = true
        notify(progress)
        Task {
            defer { busy = false }
            do {
                let result = try await operation()
                notify(result, .success)
            } catch {
                notify(error.localizedDescription, .error)
            }
        }
    }
}

private enum Palette {
    static let background = Color(red: 13 / 255, green: 16 / 255, blue: 23 / 255)
    static let surface = Color(red: 22 / 255, green: 27 / 255, blue: 38 / 255)
    static let coral = Color(red: 244 / 255, green: 63 / 255, blue: 94 / 255)
    static let teal = Color(red: 20 / 255, green: 184 / 255, blue: 166 / 255)
    static let primary = Color(red: 0.94, green: 0.96, blue: 1)
    static let muted = Color(red: 0.67, green: 0.72, blue: 0.81)
    static let line = Color.white.opacity(0.10)
}

private struct ActionStyle: ButtonStyle {
    @Environment(\.isEnabled) private var enabled
    var prominent = false
    var selected = false
    var compact = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: compact ? 11 : 12, weight: .semibold))
            .lineLimit(1)
            .foregroundStyle(prominent ? Color(red: 0.15, green: 0.025, blue: 0.05)
                             : (selected ? Palette.teal : Palette.primary))
            .padding(.horizontal, compact ? 8 : 12)
            .padding(.vertical, compact ? 6 : 8)
            .background {
                RoundedRectangle(cornerRadius: compact ? 7 : 8)
                    .fill(prominent ? Palette.coral : selected ? Palette.teal.opacity(0.15) : .white.opacity(0.07))
            }
            .overlay { RoundedRectangle(cornerRadius: compact ? 7 : 8).strokeBorder(Palette.line) }
            .opacity(enabled ? (configuration.isPressed ? 0.72 : 1) : 0.42)
    }
}

private extension View {
    func panelCard(padding: CGFloat = 16) -> some View {
        self.padding(padding)
            .background(Palette.surface, in: RoundedRectangle(cornerRadius: 12))
            .overlay { RoundedRectangle(cornerRadius: 12).strokeBorder(Palette.line) }
    }
}

private enum Page: String, CaseIterable {
    case computers = "Computers"
    case settings = "Client Settings"
    case monitors = "Multi-Monitor & Clipboard"
    case service = "Local Host Service"

    var icon: String {
        switch self {
        case .computers: return "desktopcomputer"
        case .settings: return "slider.horizontal.3"
        case .monitors: return "rectangle.on.rectangle"
        case .service: return "dot.radiowaves.left.and.right"
        }
    }
}

@MainActor
private struct ToastBar: View {
    @ObservedObject var model: WarpModel
    var compact = false

    var body: some View {
        let notice = model.notice ?? Notice(text: "Ready")
        HStack(spacing: 7) {
            if model.busy {
                ProgressView().controlSize(.mini)
            } else {
                Image(systemName: notice.icon).foregroundStyle(notice.color)
                    .accessibilityHidden(true)
            }
            Text(notice.text)
                .lineLimit(compact ? 2 : 3)
                .truncationMode(.tail)
                .textSelection(.enabled)
                .help(notice.text)
            Spacer(minLength: 0)
        }
        .font(.system(size: compact ? 11 : 12, weight: .medium))
        .foregroundStyle(Palette.primary)
        .padding(.horizontal, 10)
        .padding(.vertical, 6)
        .background(notice.color.opacity(0.10), in: RoundedRectangle(cornerRadius: 8))
    }
}

@MainActor
private struct StatusBadge: View {
    @ObservedObject var model: WarpModel
    let name: String
    var compact = false

    private var state: (String, Color) {
        if let status = model.statuses[name]?.display, status.streaming {
            return ("Streaming " + (status.app ?? "desktop"), .purple)
        }
        if model.connecting(name) { return ("Launching Moonlight…", Palette.teal) }
        if model.statuses[name] != nil {
            return (compact ? "Ready" : "Ready · \(name)", Palette.teal)
        }
        return (model.checkedHosts.contains(name) ? "Unreachable" : "Checking…", Palette.muted)
    }

    var body: some View {
        HStack(spacing: 6) {
            Circle().fill(state.1).frame(width: 6, height: 6)
            Text(state.0).lineLimit(1).help(state.0)
        }
        .font(.system(size: 11, weight: .semibold))
        .foregroundStyle(Palette.primary)
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(state.1.opacity(0.16), in: Capsule())
    }
}

@MainActor
private struct ConnectionButtons: View {
    @ObservedObject var model: WarpModel
    let name: String
    var compact = false

    var body: some View {
        HStack(spacing: 6) {
            Button { model.connect(name) } label: {
                Label("Connect", systemImage: "play.fill")
            }
            .buttonStyle(ActionStyle(prominent: true, compact: compact))
            .disabled(!model.canConnect(name))
            Button("Disconnect") { model.disconnect(name) }
                .buttonStyle(ActionStyle(compact: compact))
                .disabled(!model.canDisconnect(name))
        }
    }
}

@MainActor
private struct HostPicker: View {
    @ObservedObject var model: WarpModel

    var body: some View {
        Picker("Target host", selection: Binding(get: { model.selectedHost ?? "" }, set: { model.select($0) })) {
            if model.selectedHost == nil { Text("No hosts enrolled").tag("") }
            ForEach(model.names, id: \.self) { Text($0).tag($0) }
        }
        .frame(maxWidth: 285)
        .disabled(model.names.isEmpty)
    }
}

@MainActor
private struct HostCard: View {
    @ObservedObject var model: WarpModel
    let name: String
    let host: Host
    let openPreview: (String) -> Void

    private var route: String {
        if let status = model.statuses[name] {
            return (status.route == "zerotier" ? "ZeroTier" : "LAN") + " · " + status.host
        }
        var routes: [String] = []
        if let lan = host.lan, !lan.isEmpty { routes.append("LAN · \(lan)") }
        if let overlay = host.zerotier, !overlay.isEmpty { routes.append("ZeroTier · \(overlay)") }
        return routes.joined(separator: "   ")
    }

    var body: some View {
        let status = model.statuses[name]?.display
        VStack(alignment: .leading, spacing: 13) {
            HStack(spacing: 12) {
                Image(systemName: host.platform.icon)
                    .font(.system(size: 24, weight: .medium))
                    .foregroundStyle(Palette.teal)
                    .frame(width: 48, height: 48)
                    .background(Palette.teal.opacity(0.12), in: RoundedRectangle(cornerRadius: 10))
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: 4) {
                    Text(name).font(.system(size: 17, weight: .semibold)).lineLimit(1).help(name)
                    HStack(spacing: 6) {
                        metadata(host.platform.label)
                        if let gpu = host.gpu, !gpu.isEmpty { metadata(gpu) }
                    }
                    Text(route).font(.caption.monospaced())
                        .foregroundStyle(Palette.muted).lineLimit(1).help(route)
                }
                Spacer(minLength: 4)
                StatusBadge(model: model, name: name).layoutPriority(1)
                ConnectionButtons(model: model, name: name).fixedSize()
            }
            Divider().overlay(Palette.line)
            HStack(spacing: 7) {
                Button(model.displayMode(name).title) { model.changeMode(name) }
                    .buttonStyle(ActionStyle(selected: model.displayMode(name) == .virtual, compact: true))
                    .disabled(model.busy || status?.streaming == true || model.connecting(name))
                    .help("Choose the display mode for the next connection")
                Button {
                    model.togglePrivacy(name)
                } label: {
                    Label(status.map { $0.privateDisplay ? "Privacy On" : "Privacy Off" } ?? "Privacy —",
                          systemImage: "eyeglasses")
                }
                .buttonStyle(ActionStyle(selected: status?.privateDisplay == true, compact: true))
                .disabled(model.busy || status == nil)
                Button(status.map { "\($0.virtual_monitors) \($0.virtual_monitors == 1 ? "Screen" : "Screens")" }
                       ?? "Screens —") { model.cycleMonitors(name) }
                    .buttonStyle(ActionStyle(compact: true))
                    .disabled(model.busy || status == nil)
                Menu(model.preset(name).title) {
                    ForEach(Preset.allCases) { preset in
                        Button(preset.title) { model.setPreset(name, preset) }
                    }
                }
                .controlSize(.small)
                .fixedSize()
                .accessibilityLabel("Resolution preset")
                .disabled(model.busy || status == nil)
                if let status, status.virtual_monitors >= 2 {
                    Button("Open 2nd Screen") { openPreview(name) }
                        .buttonStyle(ActionStyle(selected: true, compact: true))
                }
            }
        }
        .panelCard()
    }

    private func metadata(_ value: String) -> some View {
        Text(value).font(.system(size: 10, weight: .medium))
            .foregroundStyle(Palette.muted).lineLimit(1).help(value)
            .padding(.horizontal, 5).padding(.vertical, 2)
            .background(Color.white.opacity(0.07), in: RoundedRectangle(cornerRadius: 4))
    }
}

@MainActor
private struct MainView: View {
    @ObservedObject var model: WarpModel
    let openPreview: (String) -> Void
    @State private var page = Page.computers
    @State private var showEnrollment = false
    @State private var enrollmentInput = ""

    var body: some View {
        HStack(spacing: 0) {
            sidebar
                .frame(width: 200)
                .background(Palette.surface.opacity(0.6))
                .overlay(alignment: .trailing) { Rectangle().fill(Palette.line).frame(width: 1) }
            VStack(spacing: 0) {
                if page == .computers { computerHeader } else { heading(page.rawValue) }
                ScrollView {
                    VStack(alignment: .leading, spacing: 12) {
                        switch page {
                        case .computers: computers
                        case .settings: clientSettings
                        case .monitors: monitorPage
                        case .service: servicePage
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 22)
                    .padding(.bottom, 14)
                }
                ToastBar(model: model)
                    .padding(.horizontal, 22)
                    .padding(.vertical, 10)
            }
        }
        .foregroundStyle(Palette.primary)
        .background(Palette.background)
        .preferredColorScheme(.dark)
        .onChange(of: page) { current in
            if current != .service { model.hideCode() }
            if current != .computers { enrollmentInput = "" }
        }
    }

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack(spacing: 9) {
                Image(systemName: "bolt.fill").font(.system(size: 19, weight: .semibold))
                    .foregroundStyle(Palette.teal)
                Text("Apollo Warp").font(.system(size: 21, weight: .semibold))
            }
            .padding(.horizontal, 10)
            .padding(.bottom, 24)

            ForEach(Page.allCases, id: \.self) { item in
                Button {
                    page = item
                } label: {
                    HStack(spacing: 9) {
                        Image(systemName: item.icon).frame(width: 17)
                        Text(item.rawValue).multilineTextAlignment(.leading)
                        Spacer(minLength: 0)
                    }
                    .font(.system(size: 13, weight: page == item ? .semibold : .medium))
                    .foregroundStyle(page == item ? Palette.teal : Palette.muted)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 11)
                    .background(page == item ? Palette.teal.opacity(0.12) : .clear,
                                in: RoundedRectangle(cornerRadius: 8))
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityAddTraits(page == item ? .isSelected : [])
            }
            Spacer()
        }
        .padding(.horizontal, 12)
        .padding(.top, 22)
    }

    private func heading(_ title: String) -> some View {
        Text(title)
            .font(.system(size: 28, weight: .semibold))
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(.horizontal, 22)
            .padding(.vertical, 18)
            .accessibilityAddTraits(.isHeader)
    }

    private var computerHeader: some View {
        HStack(spacing: 8) {
            VStack(alignment: .leading, spacing: 4) {
                Text("Computers").font(.system(size: 28, weight: .semibold))
                    .accessibilityAddTraits(.isHeader)
                HStack(spacing: 6) {
                    Circle().fill(Palette.teal).frame(width: 6, height: 6)
                    Text("\(model.onlineCount) online · \(model.hosts.count) saved")
                        .font(.caption).foregroundStyle(Palette.muted)
                }
            }
            Spacer()
            Button { model.scan() } label: { Label("Scan Network", systemImage: "magnifyingglass") }
                .buttonStyle(ActionStyle()).disabled(model.busy)
            Button {
                showEnrollment.toggle()
                if !showEnrollment { enrollmentInput = "" }
            } label: { Label("Share / Enroll", systemImage: "key") }
                .buttonStyle(ActionStyle(selected: showEnrollment))
        }
        .padding(.horizontal, 22)
        .padding(.vertical, 18)
    }

    @ViewBuilder
    private var computers: some View {
        if showEnrollment {
            VStack(alignment: .leading, spacing: 9) {
                HStack {
                    Text("Enroll a host").font(.headline)
                    Spacer()
                    Button("Copy Enrollment Code") { model.exportCode(copy: true, local: true) }
                        .buttonStyle(ActionStyle(compact: true)).disabled(model.busy)
                }
                HStack(spacing: 8) {
                    SecureField("Paste a warp:// code", text: $enrollmentInput)
                        .textFieldStyle(.roundedBorder)
                        .onSubmit { importCode() }
                    Button("Enroll") { importCode() }
                        .buttonStyle(ActionStyle(prominent: true, compact: true))
                        .disabled(model.busy || enrollmentInput.isEmpty)
                }
            }
            .panelCard()
        }
        if model.hosts.isEmpty {
            VStack(alignment: .leading, spacing: 12) {
                Image(systemName: "desktopcomputer").font(.system(size: 31)).foregroundStyle(Palette.teal)
                Text("No computers enrolled").font(.title3.weight(.semibold))
                Text("Scan Network looks for hosts on your network. Use Enroll to add a host with a warp:// code.")
                    .foregroundStyle(Palette.muted)
                Button("Enroll a Host") { showEnrollment = true }.buttonStyle(ActionStyle(selected: true))
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .panelCard(padding: 22)
        }
        ForEach(model.names, id: \.self) { name in
            if let host = model.hosts[name] {
                HostCard(model: model, name: name, host: host, openPreview: openPreview)
            }
        }
    }

    private func importCode() {
        guard !enrollmentInput.isEmpty else { return }
        model.enroll(enrollmentInput) { enrollmentInput = "" }
    }

    private var clientSettings: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 12) {
                Label("Video & Color", systemImage: "paintpalette").font(.headline)
                settingToggle("YUV 4:4:4 Crisp Text Mode (Parsec Warp)",
                              "Reduces colored fringes around red and blue text in dark IDEs.",
                              value: model.settings.crispText) { model.setToggle("yuv444", $0) }
                Divider()
                Picker("Default resolution", selection: Binding(get: { model.settings.preset }, set: { model.setDefaultPreset($0) })) {
                    ForEach(Preset.allCases) { Text($0.title).tag($0) }
                }
                .frame(maxWidth: 340)
                .disabled(model.busy)
            }
            .panelCard()
            VStack(alignment: .leading, spacing: 12) {
                Label("Keyboard & Input", systemImage: "keyboard").font(.headline)
                settingToggle("Mac Cmd ⇄ Ctrl Mapping",
                              "Maps the macOS Command key to Ctrl on the remote host.",
                              value: model.settings.swapKeys) { model.setToggle("swap-keys", $0) }
                Divider()
                settingToggle("Show Floating In-Stream Pill",
                              "Keeps the quick controls within reach at the edge of your screen.",
                              value: model.settings.floatingPill, action: { model.setFloatingPill($0) })
            }
            .panelCard()
        }
    }

    private func settingToggle(_ title: String, _ subtitle: String, value: Bool,
                               action: @escaping (Bool) -> Void) -> some View {
        Toggle(isOn: Binding(get: { value }, set: { action($0) })) {
            VStack(alignment: .leading, spacing: 4) {
                Text(title).fontWeight(.medium)
                Text(subtitle).font(.caption).foregroundStyle(Palette.muted)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .toggleStyle(.switch)
        .tint(Palette.teal)
        .disabled(model.busy)
    }

    private var monitorPage: some View {
        let name = model.selectedHost ?? ""
        let count = model.statuses[name]?.display.virtual_monitors
        return VStack(alignment: .leading, spacing: 12) {
            HStack {
                HostPicker(model: model)
                Spacer()
                Picker("Virtual displays", selection: Binding(get: { count ?? 0 },
                                                               set: { model.setMonitors(name, $0) })) {
                    ForEach(1...3, id: \.self) { number in
                        Text("\(number) \(number == 1 ? "Screen" : "Screens")").tag(number)
                    }
                }
                .pickerStyle(.segmented).labelsHidden().frame(width: 228)
                .disabled(model.busy || count == nil)
            }
            .panelCard(padding: 12)
            FrameCanvas(model: model, name: name).frame(height: 255)
            VStack(alignment: .leading, spacing: 9) {
                Text("Clipboard").font(.headline)
                HStack(spacing: 8) {
                    Button { model.clipboard(name, push: true) } label: {
                        Label("Push Local Clipboard to Host", systemImage: "arrow.up.document")
                    }
                    Button { model.clipboard(name, push: false) } label: {
                        Label("Pull Host Clipboard to Mac", systemImage: "arrow.down.document")
                    }
                }
                .buttonStyle(ActionStyle())
                .disabled(model.busy || count == nil)
                if let sync = model.clipboardHistory[name] {
                    Text("\(sync.verb) \(sync.count) characters · \(sync.time.formatted(date: .omitted, time: .standard))")
                        .font(.caption).foregroundStyle(Palette.muted)
                } else {
                    Text("No clipboard transfers for this host.").font(.caption).foregroundStyle(Palette.muted)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .panelCard()
        }
    }

    private var servicePage: some View {
        VStack(alignment: .leading, spacing: 14) {
            VStack(alignment: .leading, spacing: 12) {
                serviceStatus("Sunshine / Apollo", model.localEngineOnline)
                serviceStatus("Apollo Warp Agent · :28495", model.localAgentOnline)
                Divider()
                HStack {
                    Button { model.restart() } label: {
                        Label("Restart Local Streaming Engine", systemImage: "arrow.clockwise")
                    }
                    .disabled(model.busy || model.localAgentOnline != true)
                    Button { if let host = model.selectedHost { model.restart(host) } } label: {
                        Label("Restart Remote Streaming Engine", systemImage: "arrow.clockwise")
                    }
                    .disabled(model.busy || model.statuses[model.selected] == nil)
                    .help(model.selectedHost.map { "Restart \($0)" } ?? "Select a host first")
                }
                .buttonStyle(ActionStyle())
                HostPicker(model: model)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .panelCard()
            VStack(alignment: .leading, spacing: 12) {
                HStack {
                    Label("LAN Enrollment", systemImage: "qrcode").font(.headline)
                    Spacer()
                    if model.enrollmentCode.isEmpty {
                        Button("Show Code") { model.exportCode(copy: false, local: true) }
                    } else {
                        Button("Hide Code") { model.hideCode() }
                    }
                    Button("Copy") { model.exportCode(copy: true, local: true) }
                }
                .buttonStyle(ActionStyle())
                .disabled(model.busy)
                if !model.enrollmentCode.isEmpty {
                    HStack(alignment: .top, spacing: 14) {
                        if let qr = model.codeQR {
                            Image(nsImage: qr).interpolation(.none).resizable().scaledToFit()
                                .frame(width: 142, height: 142).padding(10).background(.white)
                                .accessibilityLabel("Enrollment QR code")
                        }
                        ScrollView {
                            Text(model.enrollmentCode)
                                .font(.system(.caption, design: .monospaced))
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .frame(height: 162)
                    }
                }
            }
            .panelCard()
        }
    }

    private func serviceStatus(_ name: String, _ online: Bool?) -> some View {
        HStack {
            Text(name).font(.headline)
            Spacer()
            Circle().fill(online == true ? Palette.teal : Palette.muted).frame(width: 7, height: 7)
            Text(online.map { $0 ? "Online" : "Unavailable" } ?? "Checking…")
                .foregroundStyle(Palette.muted)
        }
    }
}

@MainActor
private struct FrameCanvas: View {
    @ObservedObject var model: WarpModel
    let name: String
    @State private var image: NSImage?
    @State private var loadedEndpoint: FrameEndpoint?
    @State private var message = ""

    var body: some View {
        let endpoint = model.frameEndpoint(name)
        GeometryReader { geometry in
            ZStack {
                Palette.background
                if let image, let endpoint, loadedEndpoint == endpoint {
                    Image(nsImage: image).resizable().scaledToFit()
                        .frame(width: geometry.size.width, height: geometry.size.height)
                        .accessibilityLabel("Second display on \(name)")
                } else {
                    VStack(spacing: 8) {
                        Image(systemName: "rectangle.on.rectangle")
                            .font(.system(size: 27)).foregroundStyle(Palette.teal)
                        Text("Second Display").font(.headline)
                        Text(endpoint == nil ? placeholder : loadedEndpoint == endpoint ? message : "Waiting for the first frame…")
                            .font(.caption).foregroundStyle(Palette.muted)
                            .multilineTextAlignment(.center)
                    }
                    .padding(16)
                }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .clipShape(RoundedRectangle(cornerRadius: 10))
        .overlay { RoundedRectangle(cornerRadius: 10).strokeBorder(Palette.line) }
        .task(id: endpoint) { await refreshFrames(endpoint) }
    }

    private var placeholder: String {
        if name.isEmpty { return "Enroll a host to get started." }
        guard let state = model.statuses[name]?.display else { return "Waiting for \(name) to respond." }
        if !state.streaming || state.app != DisplayMode.virtual.rawValue {
            return "Connect with Warp Virtual Display to preview another screen."
        }
        return "Enable a second virtual screen to see its live preview."
    }

    private func refreshFrames(_ endpoint: FrameEndpoint?) async {
        guard !Task.isCancelled else { return }
        image = nil
        loadedEndpoint = endpoint
        message = "Waiting for the first frame…"
        guard let endpoint else { return }
        while !Task.isCancelled {
            let start = ContinuousClock.now
            do {
                let data = try await Frames.load(endpoint)
                guard !Task.isCancelled else { return }
                guard let next = NSImage(data: data) else { throw failure("The host returned an invalid image.") }
                image = next
            } catch {
                guard !Task.isCancelled else { return }
                image = nil
                message = error.localizedDescription
            }
            try? await ContinuousClock().sleep(until: start.advanced(by: .seconds(1)))
        }
    }
}

@MainActor
private struct HudPopoverView: View {
    @ObservedObject var model: WarpModel
    let openDashboard: () -> Void
    let openPreview: (String) -> Void

    var body: some View {
        let name = model.selectedHost ?? model.names.first ?? ""
        let status = model.statuses[name]?.display
        VStack(alignment: .leading, spacing: 10) {
            HStack {
                Image(systemName: "bolt.fill").foregroundStyle(Palette.teal)
                Text("Apollo Warp HUD").font(.system(size: 13, weight: .semibold))
                Spacer()
                Button("Dashboard") { openDashboard() }
                    .buttonStyle(ActionStyle(compact: true))
            }
            if !name.isEmpty {
                HStack {
                    Text(name).font(.system(size: 12, weight: .semibold))
                    Spacer()
                    StatusBadge(model: model, name: name, compact: true)
                }
                HStack(spacing: 6) {
                    Button(status?.privateDisplay == true ? "Privacy On" : "Privacy Off") {
                        model.togglePrivacy(name)
                    }
                    .buttonStyle(ActionStyle(selected: status?.privateDisplay == true, compact: true))
                    Button("\(status?.virtual_monitors ?? 1) Screens") {
                        model.cycleMonitors(name)
                    }
                    .buttonStyle(ActionStyle(compact: true))
                    if (status?.virtual_monitors ?? 1) >= 2 {
                        Button("2nd Screen") { openPreview(name) }
                            .buttonStyle(ActionStyle(selected: true, compact: true))
                    }
                }
                HStack(spacing: 6) {
                    Button("Push Clip") { model.clipboard(name, push: true) }
                        .buttonStyle(ActionStyle(compact: true))
                    Button("Pull Clip") { model.clipboard(name, push: false) }
                        .buttonStyle(ActionStyle(compact: true))
                    Spacer()
                    ConnectionButtons(model: model, name: name, compact: true)
                }
            } else {
                Text("No hosts enrolled.").font(.caption).foregroundStyle(Palette.muted)
            }
            ToastBar(model: model, compact: true)
        }
        .padding(14)
        .frame(width: 340)
        .foregroundStyle(Palette.primary)
        .background(Palette.background)
        .preferredColorScheme(.dark)
    }
}

@MainActor
private final class AppDelegate: NSObject, NSApplicationDelegate {
    private let model = WarpModel()
    private var dashboardWindow: NSWindow?
    private var previewWindows: [String: NSWindow] = [:]
    private var pillPanel: NSPanel?
    private var hudPopover: NSPopover?
    private var statusItem: NSStatusItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        model.start()
        setupStatusBar()
        setupFloatingPill()
        showDashboard()
    }

    func applicationWillTerminate(_ notification: Notification) {
        model.stop()
    }

    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showDashboard()
        return true
    }

    private func setupStatusBar() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = item.button {
            button.image = NSImage(systemSymbolName: "bolt.circle.fill", accessibilityDescription: "Apollo Warp")
            button.target = self
            button.action = #selector(toggleHudFromStatusBar(_:))
        }
        statusItem = item
    }

    @objc private func toggleHudFromStatusBar(_ sender: AnyObject?) {
        showDashboard()
    }

    private func setupFloatingPill() {
        let panel = NSPanel(
            contentRect: NSRect(x: 24, y: 520, width: 42, height: 42),
            styleMask: [.borderless, .nonactivatingPanel],
            backing: .buffered,
            defer: false
        )
        panel.level = .floating
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = true
        panel.isMovableByWindowBackground = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]

        let button = NSButton(frame: NSRect(x: 0, y: 0, width: 42, height: 42))
        button.title = "⚡"
        button.bezelStyle = .regularSquare
        button.isBordered = false
        button.wantsLayer = true
        button.layer?.cornerRadius = 21
        button.layer?.backgroundColor = NSColor(calibratedRed: 0.08, green: 0.11, blue: 0.16, alpha: 0.92).cgColor
        button.layer?.borderWidth = 1.5
        button.layer?.borderColor = NSColor(calibratedRed: 0.08, green: 0.72, blue: 0.65, alpha: 0.85).cgColor
        button.target = self
        button.action = #selector(toggleHudPopover(_:))
        panel.contentView = button
        panel.orderFrontRegardless()
        pillPanel = panel

        let popover = NSPopover()
        popover.behavior = .transient
        popover.contentSize = NSSize(width: 340, height: 210)
        popover.contentViewController = NSHostingController(
            rootView: HudPopoverView(
                model: model,
                openDashboard: { [weak self] in
                    self?.hudPopover?.performClose(nil)
                    self?.showDashboard()
                },
                openPreview: { [weak self] host in
                    self?.hudPopover?.performClose(nil)
                    self?.openPreviewWindow(host)
                }
            )
        )
        hudPopover = popover
    }

    @objc private func toggleHudPopover(_ sender: NSView) {
        guard let popover = hudPopover else { return }
        if popover.isShown {
            popover.performClose(sender)
        } else {
            popover.show(relativeTo: sender.bounds, of: sender, preferredEdge: .maxX)
        }
    }

    func showDashboard() {
        if dashboardWindow == nil {
            let window = NSWindow(
                contentRect: NSRect(x: 0, y: 0, width: 960, height: 640),
                styleMask: [.titled, .closable, .miniaturizable, .resizable],
                backing: .buffered,
                defer: false
            )
            window.title = "Apollo Warp"
            window.minSize = NSSize(width: 820, height: 540)
            window.backgroundColor = NSColor(calibratedRed: 13 / 255, green: 16 / 255, blue: 23 / 255, alpha: 1)
            window.isReleasedWhenClosed = false
            window.contentView = NSHostingView(
                rootView: MainView(model: model, openPreview: { [weak self] host in
                    self?.openPreviewWindow(host)
                })
            )
            window.center()
            dashboardWindow = window
        }
        dashboardWindow?.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func openPreviewWindow(_ host: String) {
        if let existing = previewWindows[host] {
            existing.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            return
        }
        let window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 720, height: 450),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Apollo Warp · \(host) Second Display"
        window.isReleasedWhenClosed = false
        window.contentView = NSHostingView(rootView: FrameCanvas(model: model, name: host).padding(12).background(Palette.background))
        window.center()
        previewWindows[host] = window
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }
}

let app = NSApplication.shared
private let delegate = MainActor.assumeIsolated { AppDelegate() }
app.delegate = delegate
app.run()
