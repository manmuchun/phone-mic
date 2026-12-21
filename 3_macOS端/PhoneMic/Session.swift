import Foundation

/// 解析 iPhone 发来的音频帧：
/// `[UInt32 sampleCount][UInt32 sampleRate][UInt32 channels][Int16 LE samples...]`（12 字节头）
/// 统一输出为 48kHz 单声道 Float32（多声道取平均，采样率不同则线性重采样）。
extension Data {
    /// 小端 UInt32（解析音频帧头用）。之前这个扩展在 UsbmuxClient.swift 里，简化版删文件时丢失，导致编译失败。
    func leUInt32(_ offset: Int) -> UInt32 {
        guard offset >= 0, offset + 4 <= count else { return 0 }
        let start = index(startIndex, offsetBy: offset)
        let end = index(start, offsetBy: 4)
        var value: UInt32 = 0
        for (i, byte) in self[start..<end].enumerated() {
            value |= UInt32(byte) << (8 * i)
        }
        return value
    }
}

struct AudioFrameParser {
    static let targetRate = 48000.0

    struct Frame {
        let samples: [Float]
    }

    private var buffer = Data()

    mutating func append(_ data: Data) -> [Frame] {
        buffer.append(data)
        var frames: [Frame] = []

        while buffer.count >= 12 {
            let rate = Int(buffer.leUInt32(0))
            let channels = Int(buffer.leUInt32(4))
            let sampleCount = Int(buffer.leUInt32(8))

            // 防御非法帧：清空缓冲，等下一次同步
            guard rate > 0, rate <= 384000,
                  channels > 0, channels <= 8,
                  sampleCount > 0, sampleCount <= 480000 else {
                buffer.removeAll()
                break
            }

            let payloadBytes = sampleCount * channels * 2
            let totalBytes = 12 + payloadBytes
            guard buffer.count >= totalBytes else { break }

            let start = buffer.startIndex
            let payloadStart = buffer.index(start, offsetBy: 12)
            let payloadEnd = buffer.index(start, offsetBy: totalBytes)
            let payload = buffer[payloadStart..<payloadEnd]
            buffer.removeFirst(totalBytes)

            var mono = [Float](repeating: 0, count: sampleCount)
            let bytes = [UInt8](payload)
            let totalSamples = sampleCount * channels
            if bytes.count >= totalSamples * 2 {
                for i in 0..<sampleCount {
                    var sum: Float = 0
                    for c in 0..<channels {
                        let idx = (i * channels + c) * 2
                        let raw = UInt16(bytes[idx]) | (UInt16(bytes[idx + 1]) << 8)
                        let v = Int16(bitPattern: raw)
                        sum += Float(v) / 32768.0
                    }
                    mono[i] = sum / Float(channels)
                }
            }

            if abs(Double(rate) - Self.targetRate) > 1 {
                mono = Self.resample(mono, from: Double(rate), to: Self.targetRate)
            }
            frames.append(Frame(samples: mono))
        }
        return frames
    }

    mutating func reset() {
        buffer.removeAll()
    }

    private static func resample(_ input: [Float], from srcRate: Double, to dstRate: Double) -> [Float] {
        guard !input.isEmpty, srcRate > 0, dstRate > 0 else { return input }
        let ratio = dstRate / srcRate
        let outCount = max(1, Int(Double(input.count) * ratio))
        var output = [Float](repeating: 0, count: outCount)
        for i in 0..<outCount {
            let srcPos = Double(i) / ratio
            let i0 = min(input.count - 1, Int(srcPos))
            let i1 = min(input.count - 1, i0 + 1)
            let frac = Float(srcPos - Double(i0))
            output[i] = input[i0] * (1 - frac) + input[i1] * frac
        }
        return output
    }
}


import Foundation
import os

/// 线程安全的单声道 Float32 环形缓冲：网络线程写入，音频渲染线程读取。
/// 缓冲满时丢弃最旧样本；读空时由调用方补零。
final class AudioRingBuffer {
    private let capacity: Int
    private let storage: UnsafeMutablePointer<Float>
    private var head = 0      // 读位置
    private var count = 0     // 当前样本数
    private var peak: Float = 0
    private var lock = os_unfair_lock_s()

    init(capacity: Int = 48000 * 2) {
        self.capacity = capacity
        self.storage = UnsafeMutablePointer<Float>.allocate(capacity: capacity)
        self.storage.initialize(repeating: 0, count: capacity)
    }

    deinit {
        storage.deinitialize(count: capacity)
        storage.deallocate()
    }

    func append(_ samples: [Float]) {
        guard !samples.isEmpty else { return }
        os_unfair_lock_lock(&lock)
        for s in samples {
            let a = abs(s)
            if a > peak { peak = a }
            if count == capacity {
                head = (head + 1) % capacity
                count -= 1
            }
            storage[(head + count) % capacity] = s
            count += 1
        }
        os_unfair_lock_unlock(&lock)
    }

    /// 读取最多 `requested` 个样本到 dst，返回实际读取数量（不足部分由调用方补零）。
    func read(into dst: UnsafeMutablePointer<Float>, count requested: Int) -> Int {
        os_unfair_lock_lock(&lock)
        let n = min(requested, count)
        for i in 0..<n {
            dst[i] = storage[(head + i) % capacity]
        }
        head = (head + n) % capacity
        count -= n
        os_unfair_lock_unlock(&lock)
        return n
    }

    func reset() {
        os_unfair_lock_lock(&lock)
        head = 0
        count = 0
        peak = 0
        os_unfair_lock_unlock(&lock)
    }

    /// 取出并清零峰值（用于电平表）。
    func consumePeak() -> Float {
        os_unfair_lock_lock(&lock)
        let p = peak
        peak = 0
        os_unfair_lock_unlock(&lock)
        return p
    }
}


import Foundation
import AVFoundation
import CoreAudio

/// CoreAudio 设备查询小工具。
enum AudioDestination {
    /// 找到 BlackHole（BlackHole 2ch / 16ch 等）设备的 AudioDeviceID。
    static func blackHoleDeviceID() -> AudioDeviceID? {
        for id in allDeviceIDs() {
            if let name = deviceName(id), name.localizedCaseInsensitiveContains("BlackHole") {
                return id
            }
        }
        return nil
    }

    static func defaultOutputDeviceID() -> AudioDeviceID? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var id: AudioDeviceID = 0
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        let status = AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &id)
        return status == noErr ? id : nil
    }

    static func deviceName(_ id: AudioDeviceID) -> String? {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioObjectPropertyName,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var name: CFString = "" as CFString
        var size = UInt32(MemoryLayout<CFString>.size)
        let status = withUnsafeMutablePointer(to: &name) { ptr -> OSStatus in
            AudioObjectGetPropertyData(id, &address, 0, nil, &size, ptr)
        }
        guard status == noErr else { return nil }
        return name as String
    }

    private static func allDeviceIDs() -> [AudioDeviceID] {
        var address = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain
        )
        var size: UInt32 = 0
        guard AudioObjectGetPropertyDataSize(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size) == noErr else {
            return []
        }
        let count = Int(size) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        guard AudioObjectGetPropertyData(AudioObjectID(kAudioObjectSystemObject), &address, 0, nil, &size, &ids) == noErr else {
            return []
        }
        return ids
    }
}

/// 把环形缓冲里的 48kHz 单声道样本渲染到指定输出设备。
/// 优先输出到 BlackHole（这样其他应用把它当麦克风）；找不到时退回默认输出设备（仅能监听）。
final class AudioOutput {
    private let engine = AVAudioEngine()
    private let ring: AudioRingBuffer
    private var sourceNode: AVAudioSourceNode?

    private(set) var deviceID: AudioDeviceID?
    private(set) var usingBlackHole = false
    private(set) var isRunning = false
    var destinationName: String = "默认输出设备"

    init(ring: AudioRingBuffer, preferVirtual: Bool = true) {
        self.ring = ring
        if preferVirtual, let bh = AudioDestination.blackHoleDeviceID() {
            deviceID = bh
            usingBlackHole = true
        } else {
            deviceID = AudioDestination.defaultOutputDeviceID()
            usingBlackHole = false
        }
        if let id = deviceID, let name = AudioDestination.deviceName(id) {
            destinationName = name
        }
    }

    func start() throws {
        guard !isRunning else { return }

        // 在启动引擎前指定输出设备（必须在访问 outputNode 之后设置才可靠）
        let outputNode = engine.outputNode
        if let id = deviceID, let unit = outputNode.audioUnit {
            var dev = id
            _ = AudioUnitSetProperty(
                unit,
                kAudioOutputUnitProperty_CurrentDevice,
                kAudioUnitScope_Global,
                0,
                &dev,
                UInt32(MemoryLayout<AudioDeviceID>.size)
            )
        }

        guard let format = AVAudioFormat(standardFormatWithSampleRate: 48000, channels: 1) else {
            throw NSError(domain: "PhoneMic", code: -1, userInfo: [NSLocalizedDescriptionKey: "无法创建 48kHz 音频格式"])
        }

        let ring = self.ring
        let node = AVAudioSourceNode(format: format) { _, _, frameCount, audioBufferList -> OSStatus in
            let abl = UnsafeMutableAudioBufferListPointer(audioBufferList)
            let frames = Int(frameCount)
            guard let raw = abl[0].mData else { return noErr }
            let dst = raw.assumingMemoryBound(to: Float.self)
            let got = ring.read(into: dst, count: frames)
            if got < frames {
                for i in got..<frames { dst[i] = 0 }
            }
            return noErr
        }

        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: format)
        engine.prepare()
        try engine.start()
        sourceNode = node
        isRunning = true
    }

    func stop() {
        guard isRunning else { return }
        engine.stop()
        if let node = sourceNode {
            engine.detach(node)
            sourceNode = nil
        }
        isRunning = false
    }
}


import Foundation
import Network
import Combine

enum SessionPhase: Equatable {
    case idle
    case connecting
    case connected
}

/// Mac 端会话层（简化版）：
/// - call(peer)：首页点了手机图标 → 主动连到手机 50007 端口
/// - adoptIncoming(conn)：手机点了 Mac 图标 → 接受连接
/// - 连接建立后立刻发 `HELLO Mac-<主机名>\n`，并读取对方的 `HELLO ...\n`
/// - 之后接收手机开启麦克风时发来的 PCM 帧 → 环形缓冲 → AVAudioEngine 输出（优先 BlackHole）
final class MicSessionManager: ObservableObject {
    @Published private(set) var phase: SessionPhase = .idle
    @Published private(set) var peerName = ""
    @Published private(set) var peerHelloReceived = false
    @Published private(set) var level: Float = 0
    @Published private(set) var isReceiving = false
    @Published private(set) var usingBlackHole = false
    @Published private(set) var outputName = ""
    @Published var useVirtual = true     // 本程序输出目标：true=虚拟声卡（作为麦克风），false=默认输出（仅监听）
    @Published var errorText: String?

    private let ring = AudioRingBuffer()
    private let netQueue = DispatchQueue(label: "phonemic.mac.session")
    private var output: AudioOutput?
    private var connection: NWConnection?
    private var generation = 0
    private var levelTimer: Timer?
    private var lastFrameTime = Date.distantPast

    init() {
        refreshAudioDestination()
    }

    // MARK: - 对外操作

    /// Mac 首页点了某台手机：主动连接
    func call(_ peer: PeerDevice) {
        closeCurrent()
        generation += 1
        let gen = generation
        errorText = nil
        peerName = peer.displayName
        peerHelloReceived = false
        phase = .connecting
        startOutput()
        let conn = NWConnection(to: peer.endpoint, using: .tcp)
        connection = conn
        configure(conn, gen: gen)
        conn.start(queue: netQueue)
    }

    /// 手机主动连入（PeerDiscovery 的 accepted connection）
    func adoptIncoming(_ conn: NWConnection) {
        closeCurrent()
        generation += 1
        let gen = generation
        errorText = nil
        peerName = "手机"
        peerHelloReceived = false
        phase = .connecting
        startOutput()
        connection = conn
        configure(conn, gen: gen)
        conn.start(queue: netQueue)
    }

    /// 挂断 / 返回首页
    func hangUp() {
        generation += 1
        closeCurrent()
        errorText = nil
        peerName = ""
        peerHelloReceived = false
        phase = .idle
    }

    /// 虚拟麦克风安装/卸载完成（或设备变化）后调用：重新检测 BlackHole，必要时重启输出。
    /// 输出目标取决于 useVirtual；系统默认输出/输入设备从未被本程序修改。
    func refreshAudioDestination() {
        let bh = AudioDestination.blackHoleDeviceID()
        usingBlackHole = useVirtual && bh != nil
        let targetID = (useVirtual ? bh : nil) ?? AudioDestination.defaultOutputDeviceID()
        if let id = targetID, let name = AudioDestination.deviceName(id) {
            outputName = name
        }
        if phase != .idle, output?.isRunning == true {
            output?.stop()
            output = nil
            startOutput()
        }
    }

    /// 独立功能：切换本程序输出目标（虚拟声卡 / 默认输出设备），不修改系统默认设备。
    func setOutputDestination(useVirtual: Bool) {
        self.useVirtual = useVirtual
        refreshAudioDestination()
    }

    // MARK: - 连接与握手

    private func configure(_ conn: NWConnection, gen: Int) {
        let reader = PeerStreamReader()

        conn.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                DispatchQueue.main.async {
                    guard self.generation == gen else { return }
                    if self.phase == .connecting { self.phase = .connected }
                    self.startLevelTimer()
                }
                let hello = "HELLO \(PeerDiscovery.myServiceName)\n"
                conn.send(content: Data(hello.utf8), completion: .contentProcessed { _ in })
                self.receiveLoop(conn, reader: reader, gen: gen)
            case .waiting(let err):
                DispatchQueue.main.async {
                    guard self.generation == gen else { return }
                    self.fail(gen, "无法连接：\(err.localizedDescription)（确认在同一 Wi‑Fi，且已允许本地网络权限）")
                }
            case .failed(let err):
                DispatchQueue.main.async {
                    guard self.generation == gen else { return }
                    self.fail(gen, "连接失败：\(err.localizedDescription)")
                }
            case .cancelled:
                DispatchQueue.main.async {
                    guard self.generation == gen else { return }
                    if self.phase != .idle { self.resetToIdle() }
                }
            default:
                break
            }
        }
    }

    private func receiveLoop(_ conn: NWConnection, reader: PeerStreamReader, gen: Int) {
        conn.receive(minimumIncompleteLength: 1, maximumLength: 64 * 1024) { [weak self] data, _, isComplete, error in
            guard let self else { return }
            if let data, !data.isEmpty {
                reader.feed(data, onHello: { [weak self] remote in
                    guard let self else { return }
                    let display = Self.displayName(forHello: remote)
                    DispatchQueue.main.async {
                        guard self.generation == gen else { return }
                        self.peerName = display
                        self.peerHelloReceived = true
                    }
                }, onFrames: { [weak self] frames in
                    guard let self else { return }
                    self.lastFrameTime = Date()
                    for frame in frames {
                        self.ring.append(frame.samples)
                    }
                })
            }
            if isComplete || error != nil {
                DispatchQueue.main.async {
                    guard self.generation == gen else { return }
                    self.fail(gen, "手机已断开")
                }
                return
            }
            self.receiveLoop(conn, reader: reader, gen: gen)
        }
    }

    private static func displayName(forHello hello: String) -> String {
        let trimmed = hello.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { return "手机" }
        if trimmed.hasPrefix(PhoneMicProtocol.phonePrefix) {
            let name = String(trimmed.dropFirst(PhoneMicProtocol.phonePrefix.count))
                .trimmingCharacters(in: .whitespaces)
            return name.isEmpty ? "手机" : name
        }
        return trimmed
    }

    // MARK: - 音频输出

    private func startOutput() {
        let out = AudioOutput(ring: ring, preferVirtual: useVirtual)
        output = out
        usingBlackHole = out.usingBlackHole
        outputName = out.destinationName
        do {
            try out.start()
        } catch {
            errorText = "无法启动音频输出：\(error.localizedDescription)"
        }
    }

    private func startLevelTimer() {
        levelTimer?.invalidate()
        let t = Timer(timeInterval: 0.05, repeats: true) { [weak self] _ in
            guard let self else { return }
            let peak = self.ring.consumePeak()
            let target = min(1, peak * 1.8)
            self.level = max(target, self.level * 0.85)
            self.isReceiving = Date().timeIntervalSince(self.lastFrameTime) < 0.4
        }
        RunLoop.main.add(t, forMode: .common)
        levelTimer = t
    }

    // MARK: - 清理

    private func fail(_ gen: Int, _ message: String) {
        guard generation == gen else { return }
        closeCurrent()
        generation += 1
        errorText = message
        peerName = ""
        peerHelloReceived = false
        phase = .idle
    }

    private func resetToIdle() {
        closeCurrent()
        errorText = nil
        peerName = ""
        peerHelloReceived = false
        phase = .idle
    }

    /// 关闭连接与输出，但不改 phase / peerName / errorText（由调用方决定）。
    private func closeCurrent() {
        levelTimer?.invalidate()
        levelTimer = nil
        lastFrameTime = .distantPast
        isReceiving = false
        if let conn = connection {
            connection = nil
            conn.stateUpdateHandler = nil
            conn.cancel()
        }
        output?.stop()
        output = nil
        ring.reset()
        level = 0
    }
}


import Foundation
import AppKit

enum InstallerError: LocalizedError {
    case message(String)

    var errorDescription: String? {
        switch self {
        case .message(let text):
            return text
        }
    }
}

/// Mac 端“虚拟麦克风”一键安装器：把 BlackHole 集成进 App，用户只需一次管理员授权（系统弹窗）。
///
/// 安装包来源（按优先级）：
/// 1. App 包内 Resources 里的 BlackHole*.pkg（完全离线内嵌；把官方 pkg 拖进 Xcode 的 Target → Build Phases → Copy Bundle Resources 即可）
/// 2. App 同目录（.app 旁边）的 BlackHole*.pkg
/// 3. 自动从 GitHub Releases 下载最新的 BlackHole2ch-*.pkg（需要联网）
///
/// 安装动作：一次 `with administrator privileges` 授权框内完成
/// `installer -pkg <pkg> -target / && killall coreaudiod`，
/// 然后轮询等待系统重新识别出 BlackHole 设备，成功后回调。
final class VirtualMicInstaller: ObservableObject {
    @Published private(set) var isInstalling = false
    @Published private(set) var isRestoring = false
    @Published private(set) var statusText = ""
    @Published var lastError: String?

    /// 正在安装或正在恢复时为 true（界面据此禁用按钮）。
    var isBusy: Bool { isInstalling || isRestoring }

    private let releaseAPI = URL(string: "https://api.github.com/repos/ExistentialAudio/BlackHole/releases/latest")!

    /// 在 App 包内 Resources / App 同目录里查找 BlackHole*.pkg。
    static func findLocalPackage() -> URL? {
        let fm = FileManager.default
        var dirs: [URL] = []
        if let res = Bundle.main.resourceURL { dirs.append(res) }
        dirs.append(Bundle.main.bundleURL.deletingLastPathComponent())
        dirs.append(URL(fileURLWithPath: fm.currentDirectoryPath))
        for dir in dirs {
            guard let items = try? fm.contentsOfDirectory(at: dir, includingPropertiesForKeys: nil) else { continue }
            if let pkg = items.first(where: {
                $0.pathExtension.lowercased() == "pkg" && $0.lastPathComponent.lowercased().contains("blackhole")
            }) {
                return pkg
            }
        }
        return nil
    }

    /// 主入口：后台完成“取包 → 一次授权安装 → 重启音频服务 → 等待识别”，结束后回调 onSuccess / lastError。
    func installAndSwitch(onSuccess: @escaping () -> Void) {
        guard !isInstalling else { return }
        isInstalling = true
        lastError = nil
        setStatus("准备安装虚拟麦克风（BlackHole）…")

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            do {
                let pkgURL = try self.obtainPackage()
                self.setStatus("即将弹出管理员授权窗口，请点“好 / 允许”完成安装…")
                try Self.installWithAdminAndRestart(pkgURL: pkgURL)
                self.setStatus("正在等待系统重新识别虚拟麦克风…")

                var found = AudioDestination.blackHoleDeviceID() != nil
                var attempts = 0
                while !found && attempts < 30 {
                    Thread.sleep(forTimeInterval: 0.4)
                    found = AudioDestination.blackHoleDeviceID() != nil
                    attempts += 1
                }
                Self.cleanupTemporaryPackages()

                DispatchQueue.main.async {
                    self.isInstalling = false
                    if found {
                        self.statusText = "虚拟麦克风已就绪"
                        onSuccess()
                    } else {
                        self.statusText = "未检测到 BlackHole 设备"
                        self.lastError = "安装程序已执行，但暂未检测到 BlackHole 设备。\n请退出并重新打开 PhoneMic（仍不行则重启电脑）后再试。"
                    }
                }
            } catch {
                DispatchQueue.main.async {
                    self.isInstalling = false
                    self.statusText = "安装未完成"
                    self.lastError = error.localizedDescription
                }
            }
        }
    }

    /// 一键恢复：一次管理员授权删除 HAL 里的 BlackHole 驱动并重启 coreaudiod，
    /// 等待系统不再出现 BlackHole 设备后回调 onSuccess（调用方随后切回默认输出设备）。
    func restoreAndRemove(onSuccess: @escaping () -> Void) {
        guard !isInstalling, !isRestoring else { return }
        isRestoring = true
        lastError = nil
        setStatus("准备恢复原状（删除虚拟麦克风驱动）…")

        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            guard let self else { return }
            do {
                self.setStatus("即将弹出管理员授权窗口，请点“好 / 允许”删除虚拟麦克风…")
                try Self.removeWithAdminAndRestart()
                self.setStatus("正在等待系统移除虚拟麦克风…")

                var gone = AudioDestination.blackHoleDeviceID() == nil
                var attempts = 0
                while !gone && attempts < 30 {
                    Thread.sleep(forTimeInterval: 0.4)
                    gone = AudioDestination.blackHoleDeviceID() == nil
                    attempts += 1
                }
                Self.cleanupTemporaryPackages()

                DispatchQueue.main.async {
                    self.isRestoring = false
                    if gone {
                        self.statusText = "已恢复原状（虚拟麦克风已删除）"
                        onSuccess()
                    } else {
                        self.statusText = "未完全移除 BlackHole 设备"
                        self.lastError = "卸载命令已执行，但系统里仍能检测到 BlackHole 设备。\n请退出并重新打开 PhoneMic（仍不行则重启电脑）后再试。"
                    }
                }
            } catch {
                DispatchQueue.main.async {
                    self.isRestoring = false
                    self.statusText = "恢复未完成"
                    self.lastError = error.localizedDescription
                }
            }
        }
    }

    private func setStatus(_ text: String) {
        DispatchQueue.main.async {
            self.statusText = text
        }
    }

    // MARK: - 取安装包

    private func obtainPackage() throws -> URL {
        if let local = Self.findLocalPackage() {
            setStatus("使用内嵌/本地安装包：\(local.lastPathComponent)")
            return local
        }
        setStatus("正在查询 BlackHole 最新版本…")
        let assetURL = try latestDownloadURL()
        setStatus("正在下载 \(assetURL.lastPathComponent)（约几 MB，请稍候）…")
        let dest = FileManager.default.temporaryDirectory.appendingPathComponent(assetURL.lastPathComponent)
        try Self.download(assetURL, to: dest)
        return dest
    }

    private func latestDownloadURL() throws -> URL {
        let data = try Self.httpData(releaseAPI)
        guard let json = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let assets = json["assets"] as? [[String: Any]] else {
            throw InstallerError.message("无法解析 GitHub 发布信息（可能被网络拦截）")
        }
        let pkgs: [(String, URL)] = assets.compactMap { asset in
            guard let name = asset["name"] as? String,
                  let urlString = asset["browser_download_url"] as? String,
                  name.lowercased().hasSuffix(".pkg"),
                  let url = URL(string: urlString) else { return nil }
            return (name, url)
        }
        if let twoCh = pkgs.first(where: { $0.0.lowercased().contains("2ch") }) {
            return twoCh.1
        }
        if let any = pkgs.first {
            return any.1
        }
        throw InstallerError.message("最新发布里没有找到 .pkg 安装包")
    }

    private static func httpData(_ url: URL) throws -> Data {
        let sem = DispatchSemaphore(value: 0)
        var result: Result<Data, Error> = .failure(InstallerError.message("网络请求未完成"))
        var request = URLRequest(url: url)
        request.setValue("PhoneMic", forHTTPHeaderField: "User-Agent")
        request.timeoutInterval = 30
        URLSession.shared.dataTask(with: request) { data, response, error in
            if let error = error {
                result = .failure(error)
            } else if let http = response as? HTTPURLResponse, !(200...299).contains(http.statusCode) {
                result = .failure(InstallerError.message("服务器返回 HTTP \(http.statusCode)"))
            } else {
                result = .success(data ?? Data())
            }
            sem.signal()
        }.resume()
        sem.wait()
        return try result.get()
    }

    private static func download(_ url: URL, to dest: URL) throws {
        let sem = DispatchSemaphore(value: 0)
        var result: Result<Void, Error> = .failure(InstallerError.message("下载未完成"))
        var request = URLRequest(url: url)
        request.setValue("PhoneMic", forHTTPHeaderField: "User-Agent")
        request.timeoutInterval = 120
        URLSession.shared.downloadTask(with: request) { tempURL, response, error in
            defer { sem.signal() }
            if let error = error {
                result = .failure(error)
                return
            }
            if let http = response as? HTTPURLResponse, !(200...299).contains(http.statusCode) {
                result = .failure(InstallerError.message("下载失败：HTTP \(http.statusCode)"))
                return
            }
            guard let tempURL else {
                result = .failure(InstallerError.message("下载失败：没有临时文件"))
                return
            }
            do {
                let fm = FileManager.default
                if fm.fileExists(atPath: dest.path) {
                    try fm.removeItem(at: dest)
                }
                try fm.moveItem(at: tempURL, to: dest)
                result = .success(())
            } catch {
                result = .failure(error)
            }
        }.resume()
        sem.wait()
        try result.get()
    }

    // MARK: - 一次授权完成安装 + 重启 coreaudiod

    private static func shellQuote(_ text: String) -> String {
        return "'" + text.replacingOccurrences(of: "'", with: "'\\''") + "'"
    }

    /// 把 shell 命令转成 AppleScript 字符串字面量（转义反斜杠和双引号）。
    private static func appleScriptLiteral(_ raw: String) -> String {
        var s = raw.replacingOccurrences(of: "\\", with: "\\\\")
        s = s.replacingOccurrences(of: "\"", with: "\\\"")
        return "\"\(s)\""
    }

    /// 用一次管理员授权执行 "installer -pkg ... -target /"，随后重启 coreaudiod。
    private static func installWithAdminAndRestart(pkgURL: URL) throws {
        let shell = "installer -pkg \(shellQuote(pkgURL.path)) -target / && (killall coreaudiod >/dev/null 2>&1 || true)"
        let script = "do shell script \(appleScriptLiteral(shell)) with administrator privileges"
        try runOsascript(script, cancelMessage: "已取消管理员授权，虚拟麦克风未安装。\n需要时再点一次“一键安装虚拟麦克风”。")
    }

    /// 一键恢复：删除 HAL 目录里所有名字含 BlackHole 的驱动包，然后重启 coreaudiod。
    private static func removeWithAdminAndRestart() throws {
        let hal = "/Library/Audio/Plug-Ins/HAL"
        let shell = "find \(shellQuote(hal)) -maxdepth 1 -iname '*blackhole*' -exec rm -rf {} + ; killall coreaudiod >/dev/null 2>&1 || true"
        let script = "do shell script \(appleScriptLiteral(shell)) with administrator privileges"
        try runOsascript(script, cancelMessage: "已取消管理员授权，虚拟麦克风未被删除。")
    }

    /// 执行 `osascript -e <script>`（script 里带 with administrator privileges 时系统会弹出一次授权框）。
    private static func runOsascript(_ script: String, cancelMessage: String) throws {
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/osascript")
        process.arguments = ["-e", script]
        let errPipe = Pipe()
        let outPipe = Pipe()
        process.standardError = errPipe
        process.standardOutput = outPipe
        do {
            try process.run()
        } catch {
            throw InstallerError.message("无法启动授权程序：\(error.localizedDescription)")
        }
        process.waitUntilExit()
        if process.terminationStatus != 0 {
            let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
            let errText = String(data: errData, encoding: .utf8) ?? ""
            if errText.contains("-128") || errText.lowercased().contains("cancel") {
                throw InstallerError.message(cancelMessage)
            }
            let detail = errText.trimmingCharacters(in: .whitespacesAndNewlines)
            throw InstallerError.message("操作失败：\(detail.isEmpty ? "退出码 \(process.terminationStatus)" : detail)")
        }
    }

    /// 清理我们下载到临时目录里的 BlackHole*.pkg。
    private static func cleanupTemporaryPackages() {
        let fm = FileManager.default
        let tmp = fm.temporaryDirectory
        guard let items = try? fm.contentsOfDirectory(at: tmp, includingPropertiesForKeys: nil) else { return }
        for item in items where item.pathExtension.lowercased() == "pkg"
            && item.lastPathComponent.lowercased().contains("blackhole") {
            try? fm.removeItem(at: item)
        }
    }
}
