import Network
import UIKit

/// TCP server advertised over Bonjour as _camstream._tcp.
/// phone -> PC : raw HEVC (Annex B)
/// PC -> phone : one JSON StreamSettings object per line
final class StreamServer {
    var onSettings: ((StreamSettings) -> Void)?
    var onNeedKeyframe: (() -> Void)?
    var onClient: ((String?) -> Void)?

    private var listener: NWListener?
    private var conn: NWConnection?
    private let q = DispatchQueue(label: "net")
    private var pending = 0
    private var dropping = true
    private var rx = Data()

    func start(port: UInt16) {
        let params = NWParameters.tcp
        (params.defaultProtocolStack.transportProtocol as? NWProtocolTCP.Options)?.noDelay = true
        guard let l = try? NWListener(using: params, on: NWEndpoint.Port(rawValue: port)!) else { return }
        l.service = NWListener.Service(name: UIDevice.current.name, type: "_camstream._tcp")
        l.newConnectionHandler = { [weak self] c in self?.accept(c) }
        l.start(queue: q)
        listener = l
    }

    private func accept(_ c: NWConnection) {
        conn?.cancel()
        conn = c
        pending = 0
        dropping = true
        rx = Data()
        c.stateUpdateHandler = { [weak self] st in
            guard let self = self else { return }
            switch st {
            case .ready:
                guard self.conn === c else { return }
                var name = "PC"
                if case let .hostPort(host, _) = c.endpoint { name = "\(host)" }
                self.onClient?(name)
                self.onNeedKeyframe?()
                self.receiveLoop(c)
            case .failed, .cancelled:
                if self.conn === c { self.conn = nil; self.onClient?(nil) }
            default: break
            }
        }
        c.start(queue: q)
    }

    private func receiveLoop(_ c: NWConnection) {
        c.receive(minimumIncompleteLength: 1, maximumLength: 4096) { [weak self] data, _, done, error in
            guard let self = self, self.conn === c else { return }
            if let data = data, !data.isEmpty {
                self.rx.append(data)
                while let nl = self.rx.firstIndex(of: 10) {
                    let line = self.rx.subdata(in: self.rx.startIndex..<nl)
                    self.rx.removeSubrange(self.rx.startIndex...nl)
                    if let s = try? JSONDecoder().decode(StreamSettings.self, from: line) {
                        self.onSettings?(s)
                    }
                }
            }
            if done || error != nil { c.cancel(); return }
            self.receiveLoop(c)
        }
    }

    /// If the link can't keep up, drop frames until the next keyframe instead of building latency.
    func send(_ data: Data, isKey: Bool) {
        q.async {
            guard let c = self.conn, c.state == .ready else { return }
            if self.dropping && !isKey { return }
            if self.pending > 4 {
                self.dropping = true
                self.onNeedKeyframe?()
                return
            }
            self.dropping = false
            self.pending += 1
            c.send(content: data, completion: .contentProcessed { _ in
                self.q.async { self.pending -= 1 }
            })
        }
    }
}
