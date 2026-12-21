import SwiftUI

@main
struct PhoneMicMacApp: App {
    var body: some Scene {
        WindowGroup("PhoneMic") {
            ContentView()
        }
        .windowResizability(.contentSize)
    }
}


import Foundation
import Network

/// 首页里显示的一台手机（来自 Bonjour/mDNS 浏览结果）。
struct PeerDevice: Identifiable {
    let id: String            // 完整服务名，如 "PhoneMic-Pixel 8"
    let serviceName: String
    let displayName: String   // 去掉 "PhoneMic-" 前缀后的显示名
    let endpoint: NWEndpoint
    let interfaceName: String
}

/// 三端共用协议常量（Windows / macOS / Android 保持一致）。
enum PhoneMicProtocol {
    static let serviceType = "_phonemic._tcp"
    static let port: UInt16 = 50007
    static let macPrefix = "Mac-"
    static let winPrefix = "Win-"
    static let phonePrefix = "PhoneMic-"
}

/// 读一条 TCP 连接：第一行是文本握手 `HELLO <名字>\n`，之后是二进制音频帧。
/// 可能一次 receive 里同时拿到握手和若干帧，所以用状态机累积。
final class PeerStreamReader {
    private var helloBuffer = Data()
    private var helloDone = false
    private var parser = AudioFrameParser()

    func feed(_ data: Data,
              onHello: (String) -> Void,
              onFrames: ([AudioFrameParser.Frame]) -> Void) {
        if helloDone {
            let frames = parser.append(data)
            if !frames.isEmpty { onFrames(frames) }
            return
        }
        helloBuffer.append(data)
        guard let newlineIndex = helloBuffer.firstIndex(of: 0x0A) else { return }
        let lineData = helloBuffer[helloBuffer.startIndex..<newlineIndex]
        let line = String(data: Data(lineData), encoding: .utf8) ?? ""
        let rest = Data(helloBuffer[helloBuffer.index(after: newlineIndex)...])
        helloBuffer.removeAll()
        helloDone = true
        var name = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if name.uppercased().hasPrefix("HELLO") {
            name = String(name.dropFirst(5)).trimmingCharacters(in: .whitespaces)
        }
        onHello(name)
        if !rest.isEmpty {
            let frames = parser.append(rest)
            if !frames.isEmpty { onFrames(frames) }
        }
    }
}


import Foundation
import Network
import Combine

/// Mac 端发现层（简化版）：
/// - 监听 TCP 50007，并通过 Bonjour 以 "Mac-<主机名>" 广播自己（手机首页能看到 Mac 图标）
/// - 浏览 `_phonemic._tcp`，筛出以 "PhoneMic-" 开头的手机（Mac 首页显示手机图标）
/// - 手机主动连入时通过 onIncomingConnection 交给会话层（等同于“手机点了 Mac 图标”）
final class PeerDiscovery: ObservableObject {
    @Published private(set) var peers: [PeerDevice] = []
    @Published private(set) var browseError: String?
    @Published private(set) var listenError: String?

    /// 由 ContentView 在 onAppear 里接到 MicSessionManager.adoptIncoming
    var onIncomingConnection: ((NWConnection) -> Void)?

    private let queue = DispatchQueue(label: "phonemic.mac.discovery")
    private var listener: NWListener?
    private var browser: NWBrowser?

    init() {
        startListener()
        startBrowser()
    }

    deinit {
        listener?.cancel()
        browser?.cancel()
    }

    /// 本机在局域网中的服务名，例如 "Mac-Mac-mini"。
    static var myServiceName: String {
        var host = ProcessInfo.processInfo.hostName
        if host.hasSuffix(".local") { host = String(host.dropLast(6)) }
        if host.hasSuffix(".") { host = String(host.dropLast()) }
        host = host.replacingOccurrences(of: " ", with: "-")
        if host.isEmpty { host = "Mac" }
        return String((PhoneMicProtocol.macPrefix + host).prefix(50))
    }

    // MARK: - 广播自己 + 接受手机连入

    private func startListener() {
        do {
            let params = NWParameters.tcp
            params.allowLocalEndpointReuse = true
            guard let port = NWEndpoint.Port(rawValue: PhoneMicProtocol.port) else { return }
            let l = try NWListener(using: params, on: port)
            l.service = NWListener.Service(name: Self.myServiceName, type: PhoneMicProtocol.serviceType)
            l.stateUpdateHandler = { [weak self] state in
                if case .failed(let err) = state {
                    DispatchQueue.main.async {
                        self?.listenError = err.localizedDescription
                    }
                }
            }
            l.newConnectionHandler = { [weak self] conn in
                DispatchQueue.main.async {
                    self?.onIncomingConnection?(conn)
                }
            }
            l.start(queue: queue)
            listener = l
        } catch {
            DispatchQueue.main.async {
                self.listenError = error.localizedDescription
            }
        }
    }

    // MARK: - 浏览手机

    private func startBrowser() {
        let params = NWParameters.tcp
        params.includePeerToPeer = true
        let b = NWBrowser(for: .bonjour(type: PhoneMicProtocol.serviceType, domain: nil), using: params)
        b.browseResultsChangedHandler = { [weak self] results, _ in
            self?.updatePeers(results)
        }
        b.stateUpdateHandler = { [weak self] state in
            if case .failed(let err) = state {
                DispatchQueue.main.async {
                    self?.browseError = err.localizedDescription
                }
            }
        }
        b.start(queue: queue)
        browser = b
    }

    private func updatePeers(_ results: Set<NWBrowser.Result>) {
        var list: [PeerDevice] = []
        for result in results {
            guard case let .service(name, _, _, _) = result.endpoint else { continue }
            guard name.hasPrefix(PhoneMicProtocol.phonePrefix) else { continue }
            let display = String(name.dropFirst(PhoneMicProtocol.phonePrefix.count))
                .trimmingCharacters(in: .whitespaces)
            var iface = "局域网"
            if let first = result.interfaces.first {
                switch first.type {
                case .wifi:
                    iface = "Wi‑Fi"
                case .wiredEthernet:
                    iface = "有线网络"
                default:
                    iface = "局域网"
                }
            }
            list.append(PeerDevice(
                id: name,
                serviceName: name,
                displayName: display.isEmpty ? name : display,
                endpoint: result.endpoint,
                interfaceName: iface
            ))
        }
        DispatchQueue.main.async {
            self.peers = list.sorted { $0.displayName < $1.displayName }
        }
    }
}
