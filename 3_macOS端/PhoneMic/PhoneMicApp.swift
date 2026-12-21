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
import Darwin

/// UDP 广播发现（端口 50008）：与 Android / Windows 端一致，解决 mDNS/NSD 在部分机型上收不到的问题。
final class UdpDiscovery {
    static let port: UInt16 = 50008
    private let recvQueue = DispatchQueue(label: "phonemic.mac.udp.recv")
    private let sendQueue = DispatchQueue(label: "phonemic.mac.udp.send")
    private var sock: Int32 = -1
    private var running = false
    private var peers: [String: (name: String, host: String, port: UInt16)] = [:]
    private let onPeers: ([PeerDevice]) -> Void

    init(onPeers: @escaping ([PeerDevice]) -> Void) {
        self.onPeers = onPeers
    }

    func start() {
        guard !running else { return }
        running = true
        recvQueue.async { [weak self] in
            self?.receiveLoop()
        }
        sendQueue.async { [weak self] in
            self?.sendLoop()
        }
    }

    func stop() {
        running = false
        let current = sock
        sock = -1
        if current >= 0 {
            close(current)
        }
    }

    // MARK: - 广播

    private func sendLoop() {
        while running {
            if sock < 0 {
                Thread.sleep(forTimeInterval: 0.3)
                continue
            }
            let payload = "PhoneMic|mac|\(PeerDiscovery.myServiceName)|\(PhoneMicProtocol.port)"
            let payloadLength = payload.utf8.count
            for target in broadcastTargets() {
                var addr = sockaddr_in()
                addr.sin_family = sa_family_t(AF_INET)
                addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
                addr.sin_port = UdpDiscovery.port.bigEndian
                target.withCString { cstr in
                    addr.sin_addr.s_addr = inet_addr(cstr)
                    _ = withUnsafePointer(to: &addr) { ptr in
                        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                            _ = payload.withCString { body in
                                sendto(sock, body, payloadLength, 0, sa,
                                       socklen_t(MemoryLayout<sockaddr_in>.size))
                            }
                        }
                    }
                }
            }
            Thread.sleep(forTimeInterval: 2.0)
        }
    }

    private func broadcastTargets() -> [String] {
        var targets = ["255.255.255.255"]
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return targets }
        defer { freeifaddrs(ifaddr) }
        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        while let current = ptr {
            let ifa = current.pointee
            if let addr = ifa.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) {
                let sin = addr.withMemoryRebound(to: sockaddr_in.self, capacity: 1) { $0.pointee }
                let ip = ipString(sin.sin_addr)
                let parts = ip.split(separator: ".")
                if parts.count == 4, !ip.hasPrefix("127.") {
                    let subnet = "\(parts[0]).\(parts[1]).\(parts[2]).255"
                    if !targets.contains(subnet) { targets.append(subnet) }
                }
            }
            ptr = ifa.ifa_next
        }
        return targets
    }

    // MARK: - 接收

    private func receiveLoop() {
        var s = socket(AF_INET, SOCK_DGRAM, 0)
        guard s >= 0 else { return }
        var reuse: Int32 = 1
        setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &reuse, 4)
        var broadcast: Int32 = 1
        setsockopt(s, SOL_SOCKET, SO_BROADCAST, &broadcast, 4)

        var addr = sockaddr_in()
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_port = UdpDiscovery.port.bigEndian
        addr.sin_addr.s_addr = 0
        let rc = withUnsafePointer(to: &addr) { ptr in
            ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                Darwin.bind(s, sa, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard rc == 0 else {
            close(s)
            return
        }
        sock = s

        while running {
            var buf = [UInt8](repeating: 0, count: 1024)
            var from = sockaddr_in()
            var fromLen = socklen_t(MemoryLayout<sockaddr_in>.size)
            let bufferLength = buf.count
            let n = withUnsafeMutablePointer(to: &from) { ptr in
                ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sa in
                    buf.withUnsafeMutableBytes { raw in
                        recvfrom(s, raw.baseAddress, bufferLength, 0, sa, &fromLen)
                    }
                }
            }
            guard n > 0 else {
                if !running { break }
                continue
            }
            let text = String(bytes: buf.prefix(n), encoding: .utf8) ?? ""
            let parts = text.split(separator: "|", omittingEmptySubsequences: false)
            guard parts.count >= 4, parts[0] == "PhoneMic", parts[1] == "phone" else { continue }
            let rawName = String(parts[2]).trimmingCharacters(in: .whitespaces)
            guard let port = UInt16(String(parts[3])) else { continue }
            let host = ipString(from.sin_addr)
            peers[host] = (rawName, host, port)
            publish()
        }
        if sock >= 0 {
            close(sock)
            sock = -1
        }
    }

    private func publish() {
        let snapshot = peers
        let list: [PeerDevice] = snapshot.map { key, info in
            var display = info.name
            if display.hasPrefix(PhoneMicProtocol.phonePrefix) {
                display = String(display.dropFirst(PhoneMicProtocol.phonePrefix.count))
            }
            display = display.trimmingCharacters(in: .whitespaces)
            if display.isEmpty { display = info.host }
            let nwPort = NWEndpoint.Port(rawValue: info.port) ?? NWEndpoint.Port(rawValue: PhoneMicProtocol.port)!
            return PeerDevice(
                id: "udp:" + key,
                serviceName: info.name,
                displayName: display,
                endpoint: .hostPort(host: NWEndpoint.Host(info.host), port: nwPort),
                interfaceName: "Wi‑Fi"
            )
        }.sorted { $0.displayName < $1.displayName }
        let callback = onPeers
        DispatchQueue.main.async {
            callback(list)
        }
    }

    private func ipString(_ addr: in_addr) -> String {
        var a = addr
        var buffer = [CChar](repeating: 0, count: Int(INET_ADDRSTRLEN))
        withUnsafePointer(to: &a) { ptr in
            buffer.withUnsafeMutableBufferPointer { buf in
                _ = inet_ntop(AF_INET, ptr, buf.baseAddress, socklen_t(INET_ADDRSTRLEN))
            }
        }
        return String(cString: buffer)
    }
}

final class PeerDiscovery: ObservableObject {
    @Published private(set) var peers: [PeerDevice] = []
    @Published private(set) var browseError: String?
    @Published private(set) var listenError: String?

    /// 由 ContentView 在 onAppear 里接到 MicSessionManager.adoptIncoming
    var onIncomingConnection: ((NWConnection) -> Void)?

    private let queue = DispatchQueue(label: "phonemic.mac.discovery")
    private var listener: NWListener?
    private var browser: NWBrowser?
    private var mdnsPeers: [PeerDevice] = []
    private var udpPeers: [PeerDevice] = []
    private var udp: UdpDiscovery?

    init() {
        startListener()
        startBrowser()
        startUdp()
    }

    deinit {
        listener?.cancel()
        browser?.cancel()
        udp?.stop()
    }

    private func startUdp() {
        let service = UdpDiscovery { [weak self] list in
            guard let self else { return }
            self.udpPeers = list
            self.rebuildPeers()
        }
        udp = service
        service.start()
    }

    private func rebuildPeers() {
        var merged = mdnsPeers
        let names = Set(mdnsPeers.map { $0.displayName.lowercased() })
        for peer in udpPeers where !names.contains(peer.displayName.lowercased()) {
            merged.append(peer)
        }
        peers = merged.sorted { $0.displayName < $1.displayName }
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
            self.mdnsPeers = list.sorted { $0.displayName < $1.displayName }
            self.rebuildPeers()
        }
    }
}
