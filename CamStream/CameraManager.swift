import AVFoundation
import Combine
import Foundation

enum Lens: String, CaseIterable, Identifiable {
    case ultraWide = "0.5x"
    case main = "1x"
    case tele = "5x"
    var id: String { rawValue }
    var deviceType: AVCaptureDevice.DeviceType {
        switch self {
        case .ultraWide: return .builtInUltraWideCamera
        case .main:      return .builtInWideAngleCamera
        case .tele:      return .builtInTelephotoCamera
        }
    }
}

/// Settings the PC app sends to the phone (one JSON object per line).
struct StreamSettings: Codable {
    var lens: String?
    var height: Int?    // 1080 or 2160
    var fps: Int?
    var mbps: Int?
    var flip: Bool?     // rotate 180 degrees
}

final class CameraManager: NSObject, ObservableObject, AVCaptureVideoDataOutputSampleBufferDelegate {
    let session = AVCaptureSession()
    @Published var lens: Lens = .main
    @Published var info = "Starting…"
    @Published var connectedTo: String?
    @Published var addresses = ""

    private var currentLens: Lens = .main
    private var targetFPS = 30.0
    private var maxHeight: Int32 = 2160
    private var flip = false

    private let output = AVCaptureVideoDataOutput()
    private let queue = DispatchQueue(label: "camera.queue")
    private var input: AVCaptureDeviceInput?
    private let encoder = HEVCEncoder()
    private let server = StreamServer()

    func start() {
        addresses = localAddresses().map { "\($0):5000" }.joined(separator: "   ")
        AVCaptureDevice.requestAccess(for: .video) { ok in
            guard ok else { DispatchQueue.main.async { self.info = "Camera access denied" }; return }
            self.queue.async { self.configure() }
        }
    }

    private func configure() {
        encoder.bitrate = 40_000_000
        encoder.fps = 30
        encoder.onData = { [weak self] data, isKey in self?.server.send(data, isKey: isKey) }
        server.onNeedKeyframe = { [weak self] in self?.encoder.requestKeyFrame() }
        server.onSettings = { [weak self] s in self?.apply(s) }
        server.onClient = { [weak self] name in
            DispatchQueue.main.async { self?.connectedTo = name }
        }
        server.start(port: 5000)

        output.setSampleBufferDelegate(self, queue: queue)
        output.alwaysDiscardsLateVideoFrames = true
        output.videoSettings = [kCVPixelBufferPixelFormatTypeKey as String:
                                    kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange]
        session.beginConfiguration()
        if session.canAddOutput(output) { session.addOutput(output) }
        session.commitConfiguration()

        applyLens(currentLens)
        session.startRunning()
    }

    func switchLens(to new: Lens) {
        queue.async { self.applyLens(new) }
    }

    private func apply(_ s: StreamSettings) {
        queue.async {
            if let h = s.height { self.maxHeight = Int32(h) }
            if let f = s.fps { self.targetFPS = Double(f) }
            if let m = s.mbps { self.encoder.bitrate = m * 1_000_000 }
            if let f = s.flip { self.flip = f }
            let target = s.lens.flatMap(Lens.init(rawValue:)) ?? self.currentLens
            self.applyLens(target)
        }
    }

    private func applyLens(_ new: Lens) {
        guard let device = AVCaptureDevice.default(new.deviceType, for: .video, position: .back) else {
            DispatchQueue.main.async { self.info = "\(new.rawValue) lens not available" }
            return
        }
        session.beginConfiguration()
        if let old = input { session.removeInput(old) }
        if let newInput = try? AVCaptureDeviceInput(device: device), session.canAddInput(newInput) {
            session.addInput(newInput)
            input = newInput
        }
        session.sessionPreset = .inputPriority

        var fps = targetFPS
        var fmt = bestFormat(device, fps: fps)
        if fmt == nil { fps = 30; fmt = bestFormat(device, fps: 30) }
        if let fmt = fmt, (try? device.lockForConfiguration()) != nil {
            device.activeFormat = fmt
            let d = CMTime(value: 1, timescale: CMTimeScale(fps))
            device.activeVideoMinFrameDuration = d
            device.activeVideoMaxFrameDuration = d
            device.unlockForConfiguration()
        }
        let angle: CGFloat = flip ? 180 : 0
        if let conn = output.connection(with: .video), conn.isVideoRotationAngleSupported(angle) {
            conn.videoRotationAngle = angle
        }
        session.commitConfiguration()

        currentLens = new
        encoder.fps = Int(fps)
        encoder.reset()   // new resolution/bitrate -> fresh encoder session

        let dims = CMVideoFormatDescriptionGetDimensions(device.activeFormat.formatDescription)
        let mbps = encoder.bitrate / 1_000_000
        DispatchQueue.main.async {
            self.lens = new
            self.info = "\(new.rawValue)  \(dims.width)×\(dims.height) @ \(Int(fps))fps  \(mbps) Mbps"
        }
    }

    // Largest 16:9 8-bit format up to the requested height that supports the fps.
    private func bestFormat(_ device: AVCaptureDevice, fps: Double) -> AVCaptureDevice.Format? {
        device.formats.filter { f in
            let d = CMVideoFormatDescriptionGetDimensions(f.formatDescription)
            return Int(d.height) <= Int(self.maxHeight)
                && abs(Int(d.width) * 9 - Int(d.height) * 16) <= 16
                && f.videoSupportedFrameRateRanges.contains { $0.maxFrameRate >= fps }
                && CMFormatDescriptionGetMediaSubType(f.formatDescription)
                    == kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        }.max { a, b in
            let da = CMVideoFormatDescriptionGetDimensions(a.formatDescription)
            let db = CMVideoFormatDescriptionGetDimensions(b.formatDescription)
            return Int(da.width) * Int(da.height) < Int(db.width) * Int(db.height)
        }
    }

    func captureOutput(_ output: AVCaptureOutput, didOutput sampleBuffer: CMSampleBuffer,
                       from connection: AVCaptureConnection) {
        guard let pb = CMSampleBufferGetImageBuffer(sampleBuffer) else { return }
        encoder.encode(pb, pts: CMSampleBufferGetPresentationTimeStamp(sampleBuffer))
    }
}

/// IPv4 addresses of Wi-Fi / USB-hotspot interfaces (shown on screen for manual connect).
func localAddresses() -> [String] {
    var result: [String] = []
    var ifaddr: UnsafeMutablePointer<ifaddrs>?
    guard getifaddrs(&ifaddr) == 0, let first = ifaddr else { return [] }
    defer { freeifaddrs(ifaddr) }
    for ptr in sequence(first: first, next: { $0.pointee.ifa_next }) {
        let i = ptr.pointee
        guard let a = i.ifa_addr, a.pointee.sa_family == UInt8(AF_INET) else { continue }
        let name = String(cString: i.ifa_name)
        guard name.hasPrefix("en") || name.hasPrefix("bridge") else { continue }
        var host = [CChar](repeating: 0, count: Int(NI_MAXHOST))
        getnameinfo(a, socklen_t(a.pointee.sa_len), &host, socklen_t(host.count), nil, 0, NI_NUMERICHOST)
        result.append(String(cString: host))
    }
    return result
}
