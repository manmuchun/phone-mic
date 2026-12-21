import SwiftUI
import Network
import Darwin

// MARK: - 主题

private enum Theme {
    static let ink = Color(red: 0.059, green: 0.067, blue: 0.082)       // #0F1115
    static let sub = Color(red: 0.373, green: 0.408, blue: 0.459)       // #5F6875
    static let faint = Color(red: 0.596, green: 0.635, blue: 0.702)     // #98A2B3
    static let card = Color.white
    static let border = Color(red: 0.890, green: 0.906, blue: 0.933)    // #E3E7EE
    static let pillDark = Color(red: 0.067, green: 0.075, blue: 0.094)  // #111318
    static let blue = Color(red: 0.184, green: 0.435, blue: 0.929)
    static let blueSoft = Color(red: 0.91, green: 0.941, blue: 0.996)
}

// MARK: - 通用样式

struct PillButtonStyle: ButtonStyle {
    var dark = true
    var disabled = false

    func makeBody(configuration: Configuration) -> some View {
        configuration.label
            .font(.system(size: 13, weight: .semibold, design: .rounded))
            .foregroundStyle(dark ? Color.white : Theme.ink)
            .padding(.horizontal, 18)
            .padding(.vertical, 10)
            .background(
                Capsule(style: .continuous)
                    .fill(dark ? Theme.pillDark.opacity(configuration.isPressed ? 0.8 : 1) : Color.white)
                    .overlay(Capsule(style: .continuous).stroke(dark ? Color.clear : Theme.border, lineWidth: 1))
            )
            .opacity(disabled ? 0.45 : 1)
            .scaleEffect(configuration.isPressed ? 0.98 : 1)
            .animation(.easeOut(duration: 0.12), value: configuration.isPressed)
    }
}

struct SoftBackground: View {
    var body: some View {
        GeometryReader { geo in
            ZStack {
                LinearGradient(
                    colors: [Color(red: 0.965, green: 0.969, blue: 0.980),   // #F6F7FA
                             Color(red: 0.941, green: 0.949, blue: 0.965)],  // #F0F2F6
                    startPoint: .top,
                    endPoint: .bottom
                )
                // 干净的浅色几何块（不模糊，避免整屏发雾）
                Circle().fill(Color(red: 0.918, green: 0.933, blue: 0.957))  // #EAEEF4
                    .frame(width: geo.size.width * 0.62)
                    .offset(x: geo.size.width * 0.42, y: -geo.size.height * 0.42)
                Circle().fill(Color(red: 0.918, green: 0.933, blue: 0.957))
                    .frame(width: geo.size.width * 0.46)
                    .offset(x: -geo.size.width * 0.44, y: geo.size.height * 0.46)
            }
            .ignoresSafeArea()
        }
        .allowsHitTesting(false)
    }
}

struct CardBackground: ViewModifier {
    var radius: CGFloat = 22

    func body(content: Content) -> some View {
        content
            .background(
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .fill(Theme.card)
                    .shadow(color: Color.black.opacity(0.07), radius: 14, x: 0, y: 8)
            )
            .overlay(
                RoundedRectangle(cornerRadius: radius, style: .continuous)
                    .stroke(Theme.border, lineWidth: 1)
            )
    }
}

extension View {
    func cardBackground(radius: CGFloat = 22) -> some View {
        modifier(CardBackground(radius: radius))
    }
}

// MARK: - 根视图

enum AppPage {
    case devices
    case settings
}

struct ContentView: View {
    @StateObject private var discovery = PeerDiscovery()
    @StateObject private var session = MicSessionManager()
    @StateObject private var installer = VirtualMicInstaller()
    @State private var page: AppPage = .devices
    @State private var manualPeers: [PeerDevice] = []

    var body: some View {
        ZStack {
            SoftBackground()
            Group {
                switch session.phase {
                case .idle:
                    VStack(spacing: 0) {
                        TopBar(page: $page, session: session)
                        if page == .devices {
                            HomeView(discovery: discovery, session: session, installer: installer,
                                     manualPeers: $manualPeers)
                        } else {
                            SettingsView(session: session, installer: installer)
                        }
                    }
                case .connecting, .connected:
                    TalkView(session: session)
                }
            }
        }
        .frame(minWidth: 980, minHeight: 700)
        .onAppear {
            discovery.onIncomingConnection = { conn in
                session.adoptIncoming(conn)
            }
        }
        .alert("提示", isPresented: Binding(
            get: { installer.lastError != nil },
            set: { if !$0 { installer.lastError = nil } }
        )) {
            Button("好", role: .cancel) {}
        } message: {
            Text(installer.lastError ?? "")
        }
    }
}

// MARK: - 顶栏

struct TopBar: View {
    @Binding var page: AppPage
    @ObservedObject var session: MicSessionManager

    var body: some View {
        HStack(spacing: 10) {
            ZStack {
                Circle().fill(Theme.pillDark).frame(width: 34, height: 34)
                Text("P")
                    .font(.system(size: 15, weight: .bold, design: .rounded))
                    .foregroundStyle(.white)
            }
            Text("PhoneMic")
                .font(.system(size: 17, weight: .bold, design: .rounded))
                .foregroundStyle(Theme.ink)
            Spacer().frame(width: 24)
            tabButton(title: "设备", active: page == .devices) { page = .devices }
            tabButton(title: "虚拟麦克风", active: page == .settings) { page = .settings }
            Spacer()
            Text("本机 " + (localIPText() ?? "未检测到网络"))
                .font(.system(size: 11, weight: .medium, design: .rounded))
                .foregroundStyle(Theme.sub)
                .padding(.horizontal, 14)
                .padding(.vertical, 8)
                .background(
                    Capsule(style: .continuous).fill(Color.white)
                        .overlay(Capsule(style: .continuous).stroke(Theme.border, lineWidth: 1))
                )
        }
        .padding(.horizontal, 40)
        .padding(.top, 26)
        .padding(.bottom, 8)
    }

    private func tabButton(title: String, active: Bool, action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(title)
                .font(.system(size: 13, weight: .semibold, design: .rounded))
                .foregroundStyle(active ? Color.white : Theme.ink)
                .padding(.horizontal, 18)
                .padding(.vertical, 9)
                .background(
                    Capsule(style: .continuous)
                        .fill(active ? Theme.pillDark : Color.white)
                        .overlay(Capsule(style: .continuous).stroke(active ? Color.clear : Theme.border, lineWidth: 1))
                )
        }
        .buttonStyle(.plain)
    }

    /// 取本机第一个非回环 IPv4（供手机端“手动连接”时填写）。
    private func localIPText() -> String? {
        var address: String?
        var ifaddr: UnsafeMutablePointer<ifaddrs>?
        guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return nil }
        defer { freeifaddrs(ifaddr) }
        var ptr: UnsafeMutablePointer<ifaddrs>? = first
        while let current = ptr {
            let interface = current.pointee
            if let addr = interface.ifa_addr, addr.pointee.sa_family == UInt8(AF_INET) {
                var hostname = [CChar](repeating: 0, count: Int(NI_MAXHOST))
                if getnameinfo(addr, socklen_t(addr.pointee.sa_len),
                               &hostname, socklen_t(hostname.count),
                               nil, socklen_t(0), NI_NUMERICHOST) == 0 {
                    let ip = String(cString: hostname)
                    if !ip.hasPrefix("127.") && !ip.hasPrefix("169.254.") {
                        address = ip
                        break
                    }
                }
            }
            ptr = interface.ifa_next
        }
        return address
    }
}

// MARK: - 设备页

struct DeviceCard: View {
    let peer: PeerDevice

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            ZStack {
                RoundedRectangle(cornerRadius: 24, style: .continuous)
                    .fill(Theme.blueSoft)
                    .frame(height: 128)
                Image(systemName: "iphone")
                    .font(.system(size: 48, weight: .light))
                    .foregroundStyle(Theme.ink)
            }
            .padding(.top, 18)
            .padding(.bottom, 16)
            Text(peer.displayName)
                .font(.system(size: 20, weight: .bold, design: .rounded))
                .foregroundStyle(Theme.ink)
                .lineLimit(1)
            HStack(spacing: 8) {
                Text(peer.interfaceName)
                    .font(.system(size: 10, weight: .medium, design: .rounded))
                    .foregroundStyle(Theme.sub)
                    .padding(.horizontal, 9)
                    .padding(.vertical, 4)
                    .background(
                        Capsule(style: .continuous).fill(Color.white)
                            .overlay(Capsule(style: .continuous).stroke(Theme.border, lineWidth: 1))
                    )
                Spacer()
                Text("点一下连接 →")
                    .font(.system(size: 11, weight: .semibold, design: .rounded))
                    .foregroundStyle(Theme.blue)
            }
            .padding(.top, 8)
        }
        .padding(18)
        .frame(maxWidth: .infinity, alignment: .leading)
        .cardBackground(radius: 24)
        .contentShape(RoundedRectangle(cornerRadius: 24, style: .continuous))
    }
}

struct HomeView: View {
    @ObservedObject var discovery: PeerDiscovery
    @ObservedObject var session: MicSessionManager
    @ObservedObject var installer: VirtualMicInstaller
    @Binding var manualPeers: [PeerDevice]

    @State private var showManual = false
    @State private var manualIP = ""
    @State private var manualPort = "50007"
    @State private var manualError = ""

    private var devices: [PeerDevice] {
        var seen = Set<String>()
        return (manualPeers + discovery.peers).filter { seen.insert($0.id).inserted }
    }

    private let columns = [GridItem(.adaptive(minimum: 220, maximum: 280), spacing: 18)]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("设备")
                        .font(.system(size: 30, weight: .bold, design: .rounded))
                        .foregroundStyle(Theme.ink)
                    Text("同一 Wi‑Fi 自动发现；不在同一网络时可用 USB 数据线，或开启 USB / 蓝牙网络共享后点“手动连接手机”")
                        .font(.system(size: 13, design: .rounded))
                        .foregroundStyle(Theme.sub)
                }

                HStack(spacing: 12) {
                    Button("+ 手动连接手机（输入 IP）") {
                        manualError = ""
                        showManual = true
                    }
                    .buttonStyle(PillButtonStyle())

                    if session.usingBlackHole {
                        Text("虚拟麦克风已就绪：\(session.outputName)")
                            .font(.system(size: 12, weight: .medium, design: .rounded))
                            .foregroundStyle(Theme.blue)
                            .padding(.horizontal, 14)
                            .padding(.vertical, 8)
                            .background(Capsule(style: .continuous).fill(Theme.blueSoft))
                    } else if AudioDestination.blackHoleDeviceID() == nil {
                        Button(installer.isBusy ? "正在准备安装…（请留意授权弹窗）" : "一键安装虚拟麦克风（需管理员授权）") {
                            installer.installAndSwitch { session.refreshAudioDestination() }
                        }
                        .buttonStyle(PillButtonStyle(dark: false, disabled: installer.isBusy))
                        .disabled(installer.isBusy)
                    } else {
                        Text("已切回默认输出（仅监听），可在“虚拟麦克风”页切换")
                            .font(.system(size: 12, weight: .medium, design: .rounded))
                            .foregroundStyle(Theme.sub)
                    }
                }

                if let errorText = session.errorText {
                    Text(errorText)
                        .font(.system(size: 13, design: .rounded))
                        .foregroundStyle(.red)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if let notice = discovery.browseError {
                    Text("Bonjour 浏览异常：\(notice)")
                        .font(.system(size: 12, design: .rounded))
                        .foregroundStyle(.orange)
                }

                if devices.isEmpty {
                    HStack(spacing: 28) {
                        ZStack {
                            Circle().fill(Color(red: 0.918, green: 0.941, blue: 0.980)).frame(width: 176, height: 176)
                            Circle().fill(Color(red: 0.851, green: 0.894, blue: 0.961)).frame(width: 124, height: 124)
                            Circle().fill(Color(red: 0.765, green: 0.831, blue: 0.941)).frame(width: 76, height: 76)
                            RoundedRectangle(cornerRadius: 10, style: .continuous)
                                .fill(Color.white)
                                .overlay(
                                    RoundedRectangle(cornerRadius: 10, style: .continuous)
                                        .stroke(Theme.ink, lineWidth: 3)
                                )
                                .frame(width: 40, height: 64)
                        }
                        .padding(.leading, 18)
                        VStack(alignment: .leading, spacing: 8) {
                            Text("正在搜索附近的手机…")
                                .font(.system(size: 18, weight: .bold, design: .rounded))
                                .foregroundStyle(Theme.ink)
                            Text("手机端保持前台；同一 Wi‑Fi 会自动出现，也可用“+ 手动连接手机”填手机 IP")
                                .font(.system(size: 12, design: .rounded))
                                .foregroundStyle(Theme.sub)
                            Text("不在同一网络？用数据线或网络共享，再点“+ 手动连接手机”")
                                .font(.system(size: 11, weight: .medium, design: .rounded))
                                .foregroundStyle(Theme.blue)
                                .padding(.horizontal, 10)
                                .padding(.vertical, 5)
                                .background(Capsule(style: .continuous).fill(Theme.blueSoft))
                        }
                        Spacer()
                    }
                    .padding(22)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .cardBackground(radius: 26)
                } else {
                    LazyVGrid(columns: columns, alignment: .leading, spacing: 18) {
                        ForEach(devices) { peer in
                            Button {
                                session.call(peer)
                            } label: {
                                DeviceCard(peer: peer)
                            }
                            .buttonStyle(.plain)
                        }
                    }
                }

                Text("提示：蓝牙本身不能传麦克风音频；USB / 蓝牙网络共享属于网络连接，可用“手动连接手机”输入手机显示的 IP（端口 50007）")
                    .font(.system(size: 11, design: .rounded))
                    .foregroundStyle(Theme.faint)
                    .padding(.top, 4)
            }
            .padding(.horizontal, 40)
            .padding(.top, 14)
            .padding(.bottom, 30)
        }
        .sheet(isPresented: $showManual) { manualSheet }
    }

    private var manualSheet: some View {
        VStack(alignment: .leading, spacing: 14) {
            Text("手动连接手机")
                .font(.system(size: 20, weight: .bold, design: .rounded))
                .foregroundStyle(Theme.ink)
            Text("在手机 PhoneMic 首页可以看到本机 IP。适用于 USB 网络共享 / 蓝牙网络共享 / 跨网段等场景。")
                .font(.system(size: 12, design: .rounded))
                .foregroundStyle(Theme.sub)
                .fixedSize(horizontal: false, vertical: true)
            HStack(spacing: 8) {
                TextField("手机 IP，例如 192.168.43.1", text: $manualIP)
                    .textFieldStyle(.roundedBorder)
                TextField("端口", text: $manualPort)
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 80)
            }
            if !manualError.isEmpty {
                Text(manualError)
                    .font(.system(size: 12, design: .rounded))
                    .foregroundStyle(.red)
            }
            HStack(spacing: 10) {
                Spacer()
                Button("取消") { showManual = false }
                    .buttonStyle(PillButtonStyle(dark: false))
                Button("连接") { connectManual() }
                    .buttonStyle(PillButtonStyle())
            }
        }
        .padding(26)
        .frame(width: 460)
        .background(SoftBackground())
    }

    private func connectManual() {
        var host = manualIP.trimmingCharacters(in: .whitespacesAndNewlines)
        host = host.replacingOccurrences(of: "http://", with: "")
        host = host.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
        var port = 50007
        if let colon = host.lastIndex(of: ":") {
            if let parsed = Int(host[host.index(after: colon)...]) {
                port = parsed
            }
            host = String(host[..<colon])
        } else if let parsed = Int(manualPort.trimmingCharacters(in: .whitespaces)) {
            port = parsed
        }
        guard !host.isEmpty, port > 0, port <= 65535, let nwPort = NWEndpoint.Port(rawValue: UInt16(port)) else {
            manualError = "请输入正确的手机 IP（例如 192.168.43.1）和端口（默认 50007）"
            return
        }
        let peer = PeerDevice(
            id: "manual:\(host):\(port)",
            serviceName: host,
            displayName: host,
            endpoint: .hostPort(host: NWEndpoint.Host(host), port: nwPort),
            interfaceName: "手动"
        )
        if !manualPeers.contains(where: { $0.id == peer.id }) {
            manualPeers.append(peer)
        }
        showManual = false
        session.call(peer)
    }
}

// MARK: - 虚拟麦克风页（输出目标 与 驱动管理 是两个独立功能）

struct SettingsView: View {
    @ObservedObject var session: MicSessionManager
    @ObservedObject var installer: VirtualMicInstaller

    private var hasBlackHole: Bool { AudioDestination.blackHoleDeviceID() != nil }

    private let connectionTips: [(String, String)] = [
        ("同一 Wi‑Fi", "mDNS + UDP 广播双发现，点设备卡片即可连接；首次请允许“本地网络”"),
        ("USB 数据线", "装 Android Platform Tools(adb) 后自动识别；或改用手机“USB 网络共享”"),
        ("USB / 蓝牙网络共享", "手机开网络共享后会自动发现，或用“+ 手动连接手机”输入手机显示的 IP（端口 50007）"),
        ("热点 / 跨网段", "让电脑连手机热点，或手动输入对方显示的 IP"),
        ("蓝牙本身", "系统不允许第三方应用用蓝牙传麦克风音频，请用上面任一方式"),
    ]

    var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 18) {
                VStack(alignment: .leading, spacing: 6) {
                    Text("虚拟麦克风")
                        .font(.system(size: 30, weight: .bold, design: .rounded))
                        .foregroundStyle(Theme.ink)
                    Text("只在说话时使用虚拟声卡；不用时保持系统原样（本程序从不修改系统默认输出 / 默认输入设备）")
                        .font(.system(size: 13, design: .rounded))
                        .foregroundStyle(Theme.sub)
                }

                HStack(alignment: .top, spacing: 18) {
                    // 卡片 1：输出目标（本程序自己的播放目标）
                    VStack(alignment: .leading, spacing: 12) {
                        Text("当前输出目标（仅本程序）")
                            .font(.system(size: 12, weight: .medium, design: .rounded))
                            .foregroundStyle(Theme.sub)
                        Text(outputTitle)
                            .font(.system(size: 20, weight: .bold, design: .rounded))
                            .foregroundStyle(Theme.ink)
                            .lineLimit(1)
                            .minimumScaleFactor(0.7)
                        Text(outputDesc)
                            .font(.system(size: 12, design: .rounded))
                            .foregroundStyle(Theme.sub)
                            .fixedSize(horizontal: false, vertical: true)
                        HStack(spacing: 10) {
                            Button("使用虚拟声卡（作为麦克风）") {
                                session.setOutputDestination(useVirtual: true)
                            }
                            .buttonStyle(PillButtonStyle(dark: session.useVirtual, disabled: !hasBlackHole))
                            .disabled(!hasBlackHole)

                            Button("切回默认输出（仅监听）") {
                                session.setOutputDestination(useVirtual: false)
                            }
                            .buttonStyle(PillButtonStyle(dark: !session.useVirtual))
                        }
                        .padding(.top, 4)
                    }
                    .padding(22)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .cardBackground()

                    // 卡片 2：驱动安装/卸载（独立功能）
                    VStack(alignment: .leading, spacing: 12) {
                        Text("虚拟麦克风驱动（独立功能）")
                            .font(.system(size: 12, weight: .medium, design: .rounded))
                            .foregroundStyle(Theme.sub)
                        Text(hasBlackHole ? "已安装：BlackHole 2ch" : "未安装")
                            .font(.system(size: 20, weight: .bold, design: .rounded))
                            .foregroundStyle(Theme.ink)
                        Text("安装 / 卸载驱动不会改动系统的默认输出、默认输入设备；卸载前若正在使用会先停止使用并切回原输出。")
                            .font(.system(size: 12, design: .rounded))
                            .foregroundStyle(Theme.sub)
                            .fixedSize(horizontal: false, vertical: true)
                        if hasBlackHole {
                            Button(installer.isBusy ? "正在准备卸载…（请留意授权弹窗）" : "卸载虚拟麦克风驱动（需管理员授权）") {
                                installer.restoreAndRemove {
                                    session.setOutputDestination(useVirtual: false)
                                }
                            }
                            .buttonStyle(PillButtonStyle(dark: false, disabled: installer.isBusy))
                            .disabled(installer.isBusy)
                        } else {
                            Button(installer.isBusy ? "正在准备安装…（请留意授权弹窗）" : "一键安装虚拟麦克风（需管理员授权）") {
                                installer.installAndSwitch { session.refreshAudioDestination() }
                            }
                            .buttonStyle(PillButtonStyle(dark: true, disabled: installer.isBusy))
                            .disabled(installer.isBusy)
                        }
                        if installer.isBusy || !installer.statusText.isEmpty {
                            HStack(spacing: 8) {
                                if installer.isBusy {
                                    ProgressView().controlSize(.small)
                                }
                                Text(installer.statusText)
                                    .font(.system(size: 11, design: .rounded))
                                    .foregroundStyle(Theme.sub)
                            }
                        }
                    }
                    .padding(22)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .cardBackground()
                }

                // 卡片 3：连接方式说明
                VStack(alignment: .leading, spacing: 10) {
                    Text("连接方式")
                        .font(.system(size: 12, weight: .medium, design: .rounded))
                        .foregroundStyle(Theme.sub)
                    ForEach(Array(connectionTips.enumerated()), id: \.offset) { item in
                        VStack(alignment: .leading, spacing: 2) {
                            Text("•  " + item.element.0)
                                .font(.system(size: 13, weight: .semibold, design: .rounded))
                                .foregroundStyle(Theme.ink)
                            Text(item.element.1)
                                .font(.system(size: 12, design: .rounded))
                                .foregroundStyle(Theme.sub)
                        }
                    }
                }
                .padding(22)
                .frame(maxWidth: .infinity, alignment: .leading)
                .cardBackground()
            }
            .padding(.horizontal, 40)
            .padding(.top, 14)
            .padding(.bottom, 30)
        }
    }

    private var outputTitle: String {
        if session.useVirtual && hasBlackHole {
            return "虚拟声卡 BlackHole 2ch"
        }
        return ("默认输出设备 " + session.outputName).trimmingCharacters(in: .whitespaces)
    }

    private var outputDesc: String {
        if session.useVirtual && hasBlackHole {
            return "说话时声音写入 BlackHole，其它软件把麦克风选为 “BlackHole 2ch” 即可。"
        }
        return hasBlackHole ? "说话时只从电脑扬声器播放（仅监听）。" : "未安装虚拟麦克风；说话时只会从扬声器播放。"
    }
}

// MARK: - 说话页

struct TalkView: View {
    @ObservedObject var session: MicSessionManager

    private var hasBlackHole: Bool { AudioDestination.blackHoleDeviceID() != nil }
    private var circleSize: CGFloat { 250 + CGFloat(min(1, max(0, session.level))) * 26 }

    var body: some View {
        ZStack {
            SoftBackground()
            VStack(spacing: 0) {
                HStack {
                    Button("←  返回") { session.hangUp() }
                        .buttonStyle(PillButtonStyle(dark: false))
                    Spacer()
                    Text("输出：" + (session.usingBlackHole ? session.outputName : "默认输出设备（仅监听）"))
                        .font(.system(size: 11, weight: .medium, design: .rounded))
                        .foregroundStyle(session.usingBlackHole ? Theme.blue : Theme.sub)
                        .padding(.horizontal, 14)
                        .padding(.vertical, 9)
                        .background(
                            Capsule(style: .continuous).fill(Color.white)
                                .overlay(Capsule(style: .continuous).stroke(Theme.border, lineWidth: 1))
                        )
                }
                .padding(.horizontal, 40)
                .padding(.top, 26)

                Spacer()

                ZStack {
                    Circle()
                        .fill(Color(red: 0.89, green: 0.914, blue: 0.953))
                        .frame(width: circleSize + 80, height: circleSize + 80)
                    Circle()
                        .fill(Color(red: 0.835, green: 0.882, blue: 0.953))
                        .frame(width: circleSize + 42, height: circleSize + 42)
                    Circle()
                        .fill(
                            LinearGradient(
                                colors: session.isReceiving
                                    ? [Color(red: 0.231, green: 0.51, blue: 0.965), Color(red: 0.114, green: 0.306, blue: 0.847)]
                                    : [Color(red: 0.561, green: 0.706, blue: 0.96), Color(red: 0.294, green: 0.51, blue: 0.91)],
                                startPoint: .topLeading,
                                endPoint: .bottomTrailing
                            )
                        )
                        .frame(width: circleSize, height: circleSize)
                    VStack(spacing: 8) {
                        Image(systemName: session.isReceiving ? "waveform" : "mic.fill")
                            .font(.system(size: 42, weight: .medium))
                            .foregroundStyle(.white)
                        Text(session.isReceiving ? "手机正在说话…" : "等待手机开启麦克风")
                            .font(.system(size: 14, weight: .bold, design: .rounded))
                            .foregroundStyle(.white)
                    }
                }
                .animation(.easeOut(duration: 0.08), value: session.level)

                Text(session.peerName.isEmpty ? "手机" : session.peerName)
                    .font(.system(size: 24, weight: .bold, design: .rounded))
                    .foregroundStyle(Theme.ink)
                    .padding(.top, 26)
                Text(statusLine)
                    .font(.system(size: 13, design: .rounded))
                    .foregroundStyle(Theme.sub)
                    .multilineTextAlignment(.center)
                    .padding(.top, 6)
                    .padding(.horizontal, 40)

                Spacer()

                if hasBlackHole {
                    Button(session.useVirtual ? "切回默认输出（仅监听）" : "使用虚拟声卡（作为麦克风）") {
                        session.setOutputDestination(useVirtual: !session.useVirtual)
                    }
                    .buttonStyle(PillButtonStyle(dark: false))
                    .padding(.bottom, 8)
                }
                Text(footLine)
                    .font(.system(size: 11, design: .rounded))
                    .foregroundStyle(Theme.faint)
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 40)
                    .padding(.bottom, 24)
            }
        }
    }

    private var statusLine: String {
        switch session.phase {
        case .connecting:
            return session.peerName == "手机" || session.peerName.isEmpty ? "正在等待手机连接…" : "正在连接手机…"
        case .connected:
            return "已连接 · 在手机上点一下大圆开启麦克风（再点一下关闭）"
        case .idle:
            return ""
        }
    }

    private var footLine: String {
        if session.usingBlackHole {
            return "声音已写入 \(session.outputName)：在其它软件里把麦克风选为它即可；不用时系统保持原样"
        }
        return hasBlackHole ? "当前仅从扬声器播放（仅监听）" : "未安装虚拟麦克风：当前仅从扬声器播放；可在“虚拟麦克风”页一键安装"
    }
}

#Preview {
    ContentView()
}
